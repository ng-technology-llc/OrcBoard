#!/usr/bin/env python3
"""The one judgment lead's cleanup and audit share (#822).

Two questions, answered in one place so cleanup.py and audit.py cannot disagree:

- Is an issue finished? ``issue_verdict`` returns ``(finished, evidence, heads)``.
  ``finished`` is True (reclaimable), False (still in use or not known to be
  done), or None (GitHub or the relay file could not be read; both callers
  take no action). ``heads`` lists the head commits of merged PRs.
- Did the Owner ask to keep it? ``owner_keep_verdict`` reads the project's
  keep.json (#859). It is rule 0 of ``pane_verdict`` and ``worktree_verdict``,
  so a kept resource is never reclaimed by either caller.
- Which issue does a name belong to? ``parse_name`` reads worker, relay,
  replaced-worker and temp-directory names.
- May a worktree or branch be deleted? ``worktree_verdict`` and
  ``branch_verdict`` (#823). Cleanup deletes only what these return
  ``reclaim`` for, and audit reports the same set.
- May an unregistered directory under the worktree root be deleted?
  ``directory_verdict`` (#883). A dangling ``.git`` no longer makes it
  ``has-git``, a name carrying an issue waits for that issue to finish, and
  paths ``.lead-rebuildable`` declares are not unsaved work (#2450).
- A relay file stopped half way (pid gone, step not merged) holds its issue
  only while the issue is not known to be merged: a recorded ``merged_sha``
  is ``relay-merged`` from the file alone; otherwise GitHub decides, and only
  ``merged`` or ``closed-no-pr`` counts as finished (#2450).

One run looks up each (repository, coord directory, issue) at most once, and
each (repository, issue) PR list at most once.
"""
from __future__ import annotations

import fnmatch
import filecmp
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta, timezone
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping

GH_TIMEOUT_SECONDS = 60
# A temp worktree touched inside this window may still be in use (#823 rule 9).
TEMP_WORKTREE_IDLE_SECONDS = 2 * 60 * 60
# Ignored names a worktree may hold and still be reclaimed: they rebuild from
# the source. One list for cleanup and audit (#823). Names are matched with
# fnmatch, so "*.tsbuildinfo" covers every tsbuildinfo file.
REBUILDABLE_IGNORED_NAMES = frozenset(
    {
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        "dist",
        "build",
        ".next",
        ".turbo",
        "coverage",
        ".wrangler",
        "test-results",
        ".tanstack",
        "tsconfig.tsbuildinfo",
        "*.tsbuildinfo",
        "paraglide",
        "dist-production-check",
        "worker-configuration.d.ts",
        ".svelte-kit",
        ".vite",
    }
)
# Rebuildable names that require git check-ignore confirmation (#883).
_CHECK_IGNORE_REBUILDABLE_NAMES = frozenset(
    {
        "dist",
        "build",
        "coverage",
        "test-results",
        "paraglide",
        "dist-production-check",
        "tsconfig.tsbuildinfo",
        "*.tsbuildinfo",
        "worker-configuration.d.ts",
    }
)
# The project's own list of ignored paths it regenerates (#1578): one path or
# glob per line at the root of the main checkout, "#" starts a comment.
REBUILDABLE_DECLARATION = ".lead-rebuildable"
# A declaration line naming one of these is refused: they hold work, not output.
DECLARATION_PROTECTED_NAMES = frozenset({".git", ".scratch"})
# Pure cache directory names that are unconditionally skipped in directory_verdict (#883).
PURE_CACHE_NAMES = REBUILDABLE_IGNORED_NAMES - _CHECK_IGNORE_REBUILDABLE_NAMES
HEAD_RE = re.compile(r"[0-9a-fA-F]{40,64}")
NOT_FOUND_MARKERS = ("not found", "could not resolve", "no pull requests found")

# <p>-q<n>: a relay pane or relay file name.
RELAY_NAME_RE = re.compile(r"^(?P<prefix>[a-z][a-z0-9]*)-q(?P<number>[0-9]+)$")
# What may follow the issue number in a worker name: one lowercase letter,
# then optional digits, as the dispatch docs teach (--tag <n>a, <n>b, a second
# round <n>r2). Every worker-name rule here and in cleanup.py uses this one.
WORKER_SUFFIX = r"(?:[a-z][0-9]*)?"
# <p>-<letter><n>[suffix]: a worker. The letter is not q.
WORKER_NAME_RE = re.compile(rf"^(?P<prefix>[a-z][a-z0-9]*)-[a-z](?P<number>[0-9]+){WORKER_SUFFIX}$")
# <p>-<letter><n>-old[n]: a worker that a newer worker replaced.
REPLACED_NAME_RE = re.compile(r"^(?P<prefix>[a-z][a-z0-9]*)-[a-z](?P<number>[0-9]+)-old[0-9]*$")
# <p>-<letter><n>[suffix]-<anything>: a temporary directory made for that worker.
TEMP_NAME_RE = re.compile(rf"^(?P<prefix>[a-z][a-z0-9]*)-[a-z](?P<number>[0-9]+){WORKER_SUFFIX}-.+$")

# Checked in this order: a relay name is also worker-shaped, and a replaced
# name also matches the temp pattern.
NAME_KINDS = (
    ("relay", RELAY_NAME_RE),
    ("replaced", REPLACED_NAME_RE),
    ("worker", WORKER_NAME_RE),
    ("temp", TEMP_NAME_RE),
)
ALL_KINDS = frozenset(kind for kind, _ in NAME_KINDS)
# Agents (panes) and worktrees are judged by the same numbers; temp
# directories are judged by their own name, so they are not an agent kind.
AGENT_KINDS = frozenset({"worker", "relay", "replaced"})


@dataclass(frozen=True)
class ParsedName:
    kind: str
    prefix: str
    number: str


@dataclass(frozen=True)
class Verdict:
    finished: bool | None
    evidence: str
    heads: tuple[str, ...]
    # relay: the relay file decided. issue: the issue was read. pr: the number
    # was read as a PR. missing: neither the issue nor a PR has that number.
    # unknown: GitHub could not answer.
    kind: str


@dataclass(frozen=True)
class Decision:
    """One deletion judgment. ``verdict`` is reclaim, in-use, or unsure.

    The idle verdicts (#2413) may also answer stop: stop it, never delete it.

    ``evidence`` starts with the rule that decided. ``issue`` is the issue the
    worktree or branch belongs to, if any; ``issue_state`` and ``issue_evidence``
    say what the issue verdict was.
    """

    verdict: str
    evidence: str
    issue: str | None = None
    issue_state: str | None = None
    issue_evidence: str | None = None


Gh = Callable[..., "subprocess.CompletedProcess[str]"]

_lock = threading.Lock()
_verdicts: dict[tuple[str, str, str], Future] = {}
_branch_pr_lists: dict[tuple[str, str], Future] = {}
_comment_lists: dict[tuple[str, str], Future] = {}
_self_issue: str | None = None


def set_self_issue(issue: str | None) -> None:
    """Set the self issue number for cleanup --self exemption (#826)."""
    global _self_issue
    _self_issue = str(issue).strip() if issue is not None and str(issue).strip() else None


def get_self_issue() -> str | None:
    return _self_issue


def reset_verdicts() -> None:
    """Forget every lookup so the next run asks GitHub again."""
    global _self_issue
    with _lock:
        _verdicts.clear()
        _branch_pr_lists.clear()
        _comment_lists.clear()
        _self_issue = None


def parse_name(name: str, prefixes: Iterable[str]) -> ParsedName | None:
    """Return the kind, prefix and number a worker-style name carries, or None.

    Only registered prefixes count, so a name like ``xyz-nlogo1`` or ``ab-45``
    carries no issue.
    """
    allowed = set(prefixes)
    for kind, pattern in NAME_KINDS:
        match = pattern.fullmatch(name)
        if match is not None and match.group("prefix") in allowed:
            return ParsedName(kind, match.group("prefix"), match.group("number"))
    return None


def allowed_prefixes(prefix: str | None, registered: Iterable[str]) -> set[str]:
    """The prefixes a caller may read: the one it names, if registered, else every registered one."""
    registered_set = set(registered)
    if prefix is None:
        return registered_set
    return registered_set & {prefix}


def issue_of_name(name: str, prefixes: Iterable[str], kinds: Iterable[str] = ALL_KINDS) -> str | None:
    parsed = parse_name(name, prefixes)
    if parsed is None or parsed.kind not in set(kinds):
        return None
    return parsed.number


def issue_from_names(prefix: str, names: Iterable[str]) -> str | None:
    """The issue of the first of several names (agent name, then tab label) that carries one."""
    for text in names:
        if not text:
            continue
        parsed = parse_name(text, {prefix})
        if parsed is not None:
            return parsed.number
    return None


def worktree_issue(name: str, branch: str | None, prefixes: Iterable[str]) -> str | None:
    """A worktree's issue: its issue-<n> branch first, then its directory name."""
    branch_name = re.sub(r"^refs/heads/", "", str(branch or ""))
    match = re.fullmatch(r"issue-([0-9]+)", branch_name)
    if match:
        return match.group(1)
    return issue_of_name(name, prefixes)


def worktree_issue_at(path: Path, prefixes: Iterable[str]) -> str | None:
    """worktree_issue for a checkout on disk: reads its current branch from git.

    A directory named issue-<n> also carries that issue here, as cleanup always
    read it when it reaps the containers of a worktree.
    """
    try:
        result = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_SECONDS,
        )
        branch = result.stdout.strip() if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        branch = None
    issue = worktree_issue(path.name, branch, prefixes)
    if issue is None:
        match = re.fullmatch(r"issue-([0-9]+)", path.name)
        issue = match.group(1) if match else None
    return issue


def issue_verdict(
    issue: str,
    repo: Path,
    coord_dir: Path,
    gh: Gh | None = None,
    alive: Callable[[int], bool] | None = None,
    self_issue: str | None = None,
) -> tuple[bool | None, str, list[str]]:
    verdict = judge(issue=issue, repo=repo, coord_dir=coord_dir, gh=gh, alive=alive, self_issue=self_issue)
    return verdict.finished, verdict.evidence, list(verdict.heads)


def judge(
    issue: str,
    repo: Path,
    coord_dir: Path,
    gh: Gh | None = None,
    alive: Callable[[int], bool] | None = None,
    self_issue: str | None = None,
) -> Verdict:
    """The full verdict, with the kind of number it was read as. Looked up once per run.

    ``alive`` tells whether a relay pid is running; the default asks the OS.
    A caller passes its own only when its process table is the truth (audit).
    """
    issue = str(issue)
    run = gh if gh is not None else _run_gh
    is_alive = alive if alive is not None else _pid_alive
    active_self = str(self_issue).strip() if self_issue is not None else _self_issue
    is_self = active_self is not None and active_self == issue
    key = (_resolved(repo), _resolved(coord_dir), issue) if not is_self else (_resolved(repo), _resolved(coord_dir), issue, True)
    return _memo(_verdicts, key, lambda: _judge(issue, repo, coord_dir, run, is_alive, is_self=is_self))


def branch_prs(issue: str, repo: Path, gh: Gh | None = None) -> list[dict] | None:
    """Every PR whose head is issue-<n>, or None when gh could not say. Looked up once per run."""
    issue = str(issue)
    run = gh if gh is not None else _run_gh
    key = (_resolved(repo), issue)
    return _memo(_branch_pr_lists, key, lambda: _query_branch_prs(issue, repo, run))


def _judge(
    issue: str,
    repo: Path,
    coord_dir: Path,
    run: Gh,
    is_alive: Callable[[int], bool],
    is_self: bool = False,
) -> Verdict:
    # Rule 1: a relay file decides before GitHub does.
    relay_file = coord_dir / f"relay-{issue}.json"
    relay_data: dict = {}
    if relay_file.is_file():
        relay_data = _read_relay(relay_file)
        if not is_self:
            if str(relay_data.get("step") or "").strip() == "merged":
                heads = _relay_heads(issue, repo, relay_data, run)
                if heads is None:
                    return Verdict(None, "pr-state-unavailable", (), "relay")
                return Verdict(True, "relay-merged", tuple(heads), "relay")
            if _pid_is_alive(relay_data.get("pid"), is_alive):
                return Verdict(False, "relay-running", (), "relay")
            # #2450: a relay stopped half way no longer holds a merged issue. merged_sha is written
            # only once the PR has merged, so it decides from the file alone; without it GitHub
            # decides as in rule 2, and only a finished answer (merged, closed-no-pr) counts.
            merged_sha = relay_data.get("merged_sha")
            if isinstance(merged_sha, str) and HEAD_RE.fullmatch(merged_sha):
                heads = [merged_sha]
                head = relay_data.get("head")
                if isinstance(head, str) and HEAD_RE.fullmatch(head) and head != merged_sha:
                    heads.insert(0, head)
                return Verdict(True, "relay-merged", tuple(heads), "relay")
            settled = _judge(issue, repo, coord_dir, run, is_alive, is_self=True)
            if settled.finished is True and settled.kind == "issue" and settled.evidence in ("merged", "closed-no-pr"):
                return settled
            return Verdict(False, "relay-pending", (), "relay")

    # Rule 2: without a relay file (or under --self exemption), the issue and its issue-<n> PRs decide.
    issue_res = _call(run, ["gh", "issue", "view", issue, "--json", "state,url"], repo)
    if issue_res is None:
        return Verdict(None, "issue-state-unavailable", (), "unknown")
    if issue_res.returncode != 0:
        # Rule 4: a number with no issue is looked up as a PR number.
        if _is_missing(issue_res.stderr):
            return _judge_pr_number(issue, repo, run)
        # Rule 3: any other gh failure is None.
        return Verdict(None, "issue-state-unavailable", (), "unknown")
    data = _json_object(issue_res.stdout)
    if data is None:
        return Verdict(None, "issue-state-unreadable", (), "unknown")
    state = str(data.get("state") or "").upper()
    url = str(data.get("url") or "")
    if state == "MERGED" or "/pull/" in url:
        return _judge_pr_number(issue, repo, run)
    if state == "OPEN":
        return Verdict(False, "OPEN", (), "issue")
    if state != "CLOSED":
        return Verdict(None, "issue-state-unreadable", (), "unknown")

    prs = branch_prs(issue, repo, run)
    if prs is None:
        return Verdict(None, "pr-state-unavailable", (), "issue")
    if not prs and is_self and relay_data:
        pr_num = relay_data.get("pr")
        if pr_num and not isinstance(pr_num, bool):
            pr_res = _call(run, ["gh", "pr", "view", str(pr_num), "--json", "state,mergedAt,headRefOid"], repo)
            if pr_res is not None and pr_res.returncode == 0:
                item = _json_object(pr_res.stdout)
                if item:
                    prs = [item]
    if not prs:
        return Verdict(True, "closed-no-pr", (), "issue")
    heads = list(_heads_of(prs))
    if is_self and relay_data:
        r_heads = _relay_heads(issue, repo, relay_data, run)
        if r_heads:
            for h in r_heads:
                if h not in heads:
                    heads.append(h)
    if any(_is_merged(item) for item in prs):
        return Verdict(True, "merged", tuple(heads), "issue")
    return Verdict(False, "pr-not-merged", (), "issue")


def _judge_pr_number(number: str, repo: Path, run: Gh) -> Verdict:
    res = _call(run, ["gh", "pr", "view", number, "--json", "state,mergedAt,headRefOid"], repo)
    if res is None:
        return Verdict(None, "pr-state-unavailable", (), "unknown")
    if res.returncode != 0:
        if _is_missing(res.stderr):
            return Verdict(None, "issue-and-pr-missing", (), "missing")
        return Verdict(None, "pr-state-unavailable", (), "unknown")
    data = _json_object(res.stdout)
    if data is None:
        return Verdict(None, "pr-state-unreadable", (), "unknown")
    if _is_merged(data):
        return Verdict(True, "merged", tuple(_heads_of([data])), "pr")
    if str(data.get("state") or "").upper() == "OPEN":
        return Verdict(False, "pr-open", (), "pr")
    return Verdict(False, "pr-not-merged", (), "pr")


def _relay_heads(issue: str, repo: Path, data: dict, run: Gh) -> list[str] | None:
    # The head a relay file records wins; then the merged PRs of issue-<n>;
    # then the PR the relay file names. A squash merge leaves the branch
    # commits off main, so the head is what identifies the merged work.
    head = data.get("head")
    if isinstance(head, str) and HEAD_RE.fullmatch(head):
        return [head]
    prs = branch_prs(issue, repo, run)
    if prs is not None and prs:
        heads = _heads_of(prs)
        if heads:
            return heads
    pr = data.get("pr")
    if isinstance(pr, (int, str)) and not isinstance(pr, bool) and str(pr).isdigit():
        res = _call(run, ["gh", "pr", "view", str(pr), "--json", "state,mergedAt,headRefOid"], repo)
        if res is not None and res.returncode == 0:
            item = _json_object(res.stdout)
            if item is not None and _is_merged(item):
                return _heads_of([item])
        elif res is None or res.returncode != 0:
            if prs is None:
                return None
    elif prs is None:
        return None
    return []


def _query_branch_prs(issue: str, repo: Path, run: Gh) -> list[dict] | None:
    res = _call(
        run,
        ["gh", "pr", "list", "--head", f"issue-{issue}", "--state", "all", "--json", "state,mergedAt,headRefOid"],
        repo,
    )
    if res is None or res.returncode != 0:
        return None
    try:
        data = json.loads(res.stdout)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(data, list):
        return None
    return [item for item in data if isinstance(item, dict)]


def _is_merged(item: dict) -> bool:
    return item.get("state") == "MERGED" or bool(item.get("mergedAt"))


def _heads_of(items: list[dict]) -> list[str]:
    heads: list[str] = []
    for item in items:
        if not _is_merged(item):
            continue
        head = item.get("headRefOid")
        if isinstance(head, str) and HEAD_RE.fullmatch(head) and head not in heads:
            heads.append(head)
    return heads


def _is_missing(stderr: str | None) -> bool:
    text = (stderr or "").lower()
    return any(marker in text for marker in NOT_FOUND_MARKERS)


def _json_object(text: str | None) -> dict | None:
    try:
        data = json.loads(text or "")
    except (json.JSONDecodeError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _read_relay(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _pid_is_alive(pid: object, is_alive: Callable[[int], bool]) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    return is_alive(pid)


def _pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _call(run: Gh, argv: list[str], repo: Path) -> subprocess.CompletedProcess | None:
    try:
        return run(argv, cwd=repo)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None


def _run_gh(argv: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        argv,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=GH_TIMEOUT_SECONDS,
        check=False,
    )


def _resolved(path: Path) -> str:
    try:
        return str(Path(path).resolve())
    except OSError:
        return str(path)


def _memo(table: dict, key: tuple, compute: Callable[[], object]):
    """Run compute once per key; concurrent callers for the same key wait on its result."""
    with _lock:
        future = table.get(key)
        owner = future is None
        if owner:
            future = Future()
            table[key] = future
    if not owner:
        return future.result()
    try:
        value = compute()
    except BaseException as exc:
        future.set_exception(exc)
        raise
    future.set_result(value)
    return value


# ---------------------------------------------------------------------------
# #823: may a worktree or a branch be deleted?
#
# Rules for a worktree, first match wins. Each returns a Decision.
#   0  the main checkout: in-use, never judged further
#   1  registered and missing, or prunable: reclaim
#   2  locked: unsure
#   3  a live process inside: in-use; processes unreadable: unsure
#   4  its issue (branch issue-<n>, else the name) is open: in-use; unknown: unsure.
#      A relay file stopped half way (pid gone, step not merged) no longer holds
#      a merged issue (#2450): a recorded merged_sha is relay-merged, else GitHub
#      decides and only merged or closed-no-pr counts as finished
#   5  tracked or untracked changes: unsure uncommitted
#   6  ignored paths: each must be rebuildable (REBUILDABLE_IGNORED_NAMES,
#      generated files under project.inlang, or Playwright test outputs
#      e2e/results, playwright-report, blob-report), a path the main
#      checkout's .lead-rebuildable declares (#1578), or a file identical to
#      the same path in the main checkout; otherwise unsure ignored-files
#   7  under a session temp directory (/tmp/claude-*): unsure session-temp
#   8  commits no remote and no merged PR head holds: unsure commits-after-merge
#      (a merge after the PR head counts only when clean_merge cannot reproduce it)
#      (merged PR) or unmerged (no PR); an unreadable merged head is
#      pr-head-unavailable
#   9  under a temp directory and touched within the idle window: unsure recent
#  10  issue finished: reclaim; no issue, detached, under a temp directory: reclaim;
#      anything else: unsure no-issue
#
# Unregistered directories under the worktree root are judged by
# directory_verdict (#883); a dangling .git, an issue that must be finished and
# the .lead-rebuildable declaration are its rules 3, 3a and 6 (#2450).
# ---------------------------------------------------------------------------


def worktree_records(repo: Path) -> list[dict] | None:
    """Every registration of repo's worktrees, main checkout first; None when git cannot say."""
    try:
        res = subprocess.run(
            ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    records: list[dict] = []
    current: dict = {}
    for line in [*res.stdout.splitlines(), ""]:
        if not line:
            if current:
                records.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            current = {"path": Path(value)}
        elif key == "branch":
            current["branch"] = re.sub(r"^refs/heads/", "", value)
        elif key == "detached":
            current["detached"] = True
        elif key == "locked":
            current["locked"] = value or True
        elif key == "prunable":
            current["prunable"] = value or True
    return records


def worktree_started_at(path: Path) -> datetime | None:
    """Read the creation time (st_birthtime) of a worktree directory as a UTC datetime."""
    try:
        st = path.stat()
        birthtime = getattr(st, "st_birthtime", None)
        if birthtime is None:
            birthtime = st.st_ctime
        return datetime.fromtimestamp(birthtime, tz=timezone.utc)
    except OSError:
        return None


def worktree_verdict(
    path: Path,
    repo: Path,
    coord_dir: Path,
    prefixes: Iterable[str],
    target: str,
    pids: list[int] | None,
    gh: Gh | None = None,
    alive: Callable[[int], bool] | None = None,
    issue_lookup: Callable[[str], tuple] | None = None,
    started_at: datetime | None = None,
    status_reader: Callable[[Path], tuple[bool, bool, list[tuple[str, bool]]]] | None = None,
) -> Decision:
    """May this registered worktree of repo be deleted? See the rule list above.

    ``pids`` are the processes running inside the worktree, or None when the
    process table could not be read. ``target`` is the branch PRs merge into.
    ``issue_lookup(issue)`` returns ``(finished, evidence, heads)`` like
    ``issue_verdict``; a caller that has its own lookup passes it, otherwise
    the shared ``judge`` answers.
    """
    records = worktree_records(repo)
    if records is None:
        return Decision("unsure", "registrations-unavailable")
    wanted = _same_key(path)
    if records and _same_key(records[0]["path"]) == wanted:
        return Decision("in-use", "main-checkout")
    record = next((item for item in records if _same_key(item["path"]) == wanted), None)
    if record is None:
        return Decision("unsure", "not-registered")

    # The issue is named on every decision below, so cleanup can keep the
    # issue's branches while this worktree is kept, whatever the rule.
    issue = worktree_issue(path.name, record.get("branch"), prefixes)

    # Rule 0 (#859): a worktree the Owner asked to keep, by its name or its path
    kept = owner_keep_verdict(coord_dir, names=(path.name,), paths=(path,))
    if kept is not None:
        return Decision(kept[0], kept[1], issue)

    # Rule 1
    if record.get("prunable"):
        return Decision("reclaim", "prunable", issue)
    if not path.exists():
        return Decision("reclaim", "missing-directory", issue)
    if path.is_symlink() or not path.is_dir():
        return Decision("unsure", "not-a-directory", issue)

    # Rule 2
    if record.get("locked"):
        return Decision("unsure", "locked", issue)

    # Rule 3
    if pids is None:
        return Decision("unsure", "process-unavailable", issue)
    if pids:
        pid_text = ",".join(str(pid) for pid in sorted(pids))
        return Decision("in-use", f"process pids={pid_text}", issue)

    # Rule 4
    merged = False
    heads: tuple[str, ...] = ()
    issue_evidence: str | None = None
    if issue is not None:
        if issue_lookup is not None:
            finished, evidence, found_heads = issue_lookup(issue)
        else:
            judged = judge(issue=issue, repo=repo, coord_dir=coord_dir, gh=gh, alive=alive)
            finished, evidence, found_heads = judged.finished, judged.evidence, judged.heads
        if finished is None:
            return Decision("unsure", evidence, issue, None, evidence)
        if finished is False:
            return Decision("in-use", "not-finished", issue, "not-finished", evidence)
        merged = evidence != "closed-no-pr"
        heads = (found_heads,) if isinstance(found_heads, str) else tuple(found_heads or ())
        issue_evidence = evidence

    # Rules 5 and 6
    readable, dirty, ignored = (status_reader or _worktree_status)(path)
    if not readable:
        return Decision("unsure", "status-unavailable", issue)
    if dirty:
        return Decision("unsure", "uncommitted", issue)
    declared = read_declaration(repo)[0] if ignored else []
    for entry, is_dir in ignored:
        if not _rebuildable_ignored(path, repo, entry, is_dir, declared):
            return Decision("unsure", "ignored-files", issue)

    # Rule 7
    if is_session_temp(path):
        return Decision("unsure", "session-temp", issue)

    # Rule 8
    if merged:
        outside = _commits_outside(path, heads, target) if heads else None
        if outside is None:
            return Decision("unsure", "pr-head-unavailable", issue)
        if outside:
            return Decision("unsure", "commits-after-merge", issue)
    else:
        outside = _commits_outside(path, (), target)
        if outside is None:
            return Decision("unsure", "unmerged-unavailable", issue)
        if outside:
            return Decision("unsure", "unmerged", issue)

    # Rule 9
    if is_temp_path(path):
        try:
            idle_since = newest_worktree_mtime(path)
        except OSError:
            return Decision("unsure", "status-unavailable", issue)
        if time.time() - idle_since < TEMP_WORKTREE_IDLE_SECONDS:
            return Decision("unsure", "recent", issue)

    # Rule 10
    if issue is not None:
        return Decision("reclaim", "finished", issue, "finished", issue_evidence)
    if is_temp_path(path) and record.get("detached"):
        return Decision("reclaim", "detached-clean-idle")
    start_time = started_at if started_at is not None else worktree_started_at(path)
    finished = lead_finished(coord_dir, path.name, start_time)
    if finished is True:
        return Decision("reclaim", "lead-finished")
    if finished is None:
        return Decision("unsure", "finished-unreadable")
    return Decision("unsure", "no-issue")


def branch_verdict(ref: str, repo: Path, target: str, heads: Iterable[str], remote: bool) -> Decision:
    """May a branch be deleted? ``ref`` is issue-<n> (local) or origin/issue-<n> (remote).

    Only commits that neither a merged PR head nor the target holds count. For a
    local branch, a commit that any origin ref holds is safe; the remote branch
    itself must not count as safe, or it would protect itself.
    """
    cmd = ["git", "-C", str(repo), "rev-list", "--count", ref, "--not", *heads, f"origin/{target}"]
    if not remote:
        cmd.append("--remotes=origin")
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=GH_TIMEOUT_SECONDS, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return Decision("unsure", "branch-unavailable")
    if res.returncode != 0:
        return Decision("unsure", "branch-unavailable")
    try:
        count = int(res.stdout.strip())
    except ValueError:
        return Decision("unsure", "branch-unavailable")
    if count > 0:
        return Decision("unsure", "unmerged-remote-commits" if remote else "unmerged-commits")
    return Decision("reclaim", "no-unmerged-commits")


def default_target(repo: Path) -> str:
    """The branch origin's HEAD names (origin/HEAD), else main."""
    try:
        res = subprocess.run(
            ["git", "-C", str(repo), "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"],
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "main"
    name = res.stdout.strip() if res.returncode == 0 else ""
    if name.startswith("origin/") and len(name) > len("origin/"):
        return name[len("origin/"):]
    return "main"


def is_temp_path(path: Path) -> bool:
    resolved = _resolve(path)
    roots = {Path("/tmp").resolve(), Path(tempfile.gettempdir()).resolve()}
    return any(resolved == root or root in resolved.parents for root in roots)


def is_session_temp(path: Path) -> bool:
    resolved = _resolve(path)
    for root in {Path("/tmp").resolve(), Path("/private/tmp").resolve()}:
        try:
            relative = resolved.relative_to(root)
        except ValueError:
            continue
        if relative.parts and relative.parts[0].startswith("claude-"):
            return True
    return False


def newest_worktree_mtime(path: Path) -> float:
    newest = path.stat().st_mtime
    for root, dirs, files in os.walk(path):
        dirs[:] = [name for name in dirs if name != ".git"]
        for name in [*dirs, *(name for name in files if name != ".git")]:
            try:
                newest = max(newest, (Path(root) / name).stat().st_mtime)
            except OSError:
                continue
    return newest


def _same_key(path: Path) -> str:
    return str(_resolve(Path(path)))


def _resolve(path: Path) -> Path:
    try:
        return Path(path).resolve()
    except OSError:
        return Path(path)


# The Owner's keep list (#859). Each project's coordination directory may hold
# keep.json, written only by keep.py. An entry names a resource the Owner asked
# to keep: a name (worker, tab, worktree directory) or an absolute path (a
# worktree, or a directory in the main checkout). A kept resource is in use and
# is never reclaimed. Rule 0 of every verdict reads it first (owner_keep_verdict),
# so the audit and cleanup cannot disagree about it.
KEEP_FILE_NAME = "keep.json"
KEEP_VERSION = 1
OWNER_KEEP_EVIDENCE = "owner-keep"
KEEP_UNREADABLE_EVIDENCE = "keep-unreadable"


def keep_entries(coord_dir: Path | None) -> list[dict] | None:
    """The entries of this project's keep.json (#859).

    [] when there is no file; None when the file exists but cannot be read.
    An unreadable file must not reclaim anything, so callers treat None as unsure.
    """
    if coord_dir is None:
        return []
    path = coord_dir / KEEP_FILE_NAME
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != KEEP_VERSION:
        return None
    entries = data.get("entries")
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        target = entry.get("target")
        if not isinstance(target, str) or not target.strip():
            return None
    return entries


def keep_is_path(target: str) -> bool:
    """A keep target is a path when it contains a separator; names never do."""
    return "/" in target


def keep_target_text(target: str) -> str:
    """The stored form of a keep target: a path is absolute and resolved, a name is stripped."""
    text = target.strip()
    if keep_is_path(text):
        return str(_resolve(Path(text).expanduser()))
    return text


def owner_keep_names(coord_dir: Path | None) -> frozenset[str] | None:
    """Every spelling a keep.json entry answers to, or None when the file is unreadable.

    A path is listed as stored and as resolved, so a caller that compares raw
    path strings still sees it.
    """
    entries = keep_entries(coord_dir)
    if entries is None:
        return None
    names: set[str] = set()
    for entry in entries:
        target = str(entry["target"]).strip()
        names.add(target)
        if keep_is_path(target):
            names.add(keep_target_text(target))
    return frozenset(names)


def pane_paths(agent: dict | None, cwd: str | Path | None = None) -> list[Path]:
    """The absolute working directories a pane is known by: the caller's cwd and the agent's own (#859)."""
    raw = [cwd, *((agent or {}).get(key) for key in ("cwd", "foreground_cwd"))]
    paths = [Path(str(item).strip()) for item in raw if item and str(item).strip()]
    return [path for path in paths if path.is_absolute()]


def owner_keep_verdict(
    coord_dir: Path | None,
    names: Iterable[str] = (),
    paths: Iterable[Path] = (),
) -> tuple[str, str] | None:
    """Rule 0 (#859): (verdict, evidence) when keep.json names the resource, else None.

    A name matches a target name exactly. A path matches a target path when it
    is that path or lies under it. An unreadable keep.json answers
    ("unsure", "keep-unreadable") for every resource of its project.
    """
    entries = keep_entries(coord_dir)
    if entries is None:
        return ("unsure", KEEP_UNREADABLE_EVIDENCE)
    if not entries:
        return None
    wanted_names = {str(name).strip() for name in names if name and str(name).strip()}
    wanted_paths = [_resolve(Path(path)) for path in paths]
    for entry in entries:
        target = str(entry["target"]).strip()
        if keep_is_path(target):
            kept = _resolve(Path(target).expanduser())
            if any(path == kept or kept in path.parents for path in wanted_paths):
                return ("in-use", OWNER_KEEP_EVIDENCE)
        elif target in wanted_names:
            return ("in-use", OWNER_KEEP_EVIDENCE)
    return None


FINISHED_FILE_NAME = "finished.json"
FINISHED_VERSION = 1
_dry_run_finished: dict[tuple[Path | None, str], datetime] = {}


def set_dry_run_finished(coord_dir: Path | None, entries: dict[str, datetime]) -> None:
    for name, finished_at in entries.items():
        _dry_run_finished[(coord_dir, name.strip())] = finished_at


def clear_dry_run_finished() -> None:
    _dry_run_finished.clear()


def lead_finished(
    coord_dir: Path | None,
    name: str,
    started_at: datetime | None,
) -> bool | None:
    """Check if name is declared finished in finished.json (#881).

    Returns:
    - None when finished.json exists but is unreadable or malformed (unsure finished-unreadable).
    - True when name is in finished.json and started_at <= finished_at.
    - False when finished.json is missing, name is not found, started_at is None, or started_at > finished_at.
    """
    clean_name = str(name or "").strip()
    if not clean_name:
        return False

    target_dt: datetime | None = None
    if coord_dir is not None:
        path = coord_dir / FINISHED_FILE_NAME
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
            if not isinstance(data, dict) or data.get("version") != FINISHED_VERSION:
                return None
            entries = data.get("entries")
            if not isinstance(entries, list):
                return None
            found_entry = None
            for item in entries:
                if not isinstance(item, dict):
                    return None
                item_name = item.get("name")
                item_finished_at = item.get("finished_at")
                if not isinstance(item_name, str) or not isinstance(item_finished_at, str):
                    return None
                if item_name.strip() == clean_name:
                    found_entry = item
            if found_entry is not None:
                try:
                    target_dt = datetime.fromisoformat(
                        str(found_entry["finished_at"]).strip().replace("Z", "+00:00")
                    )
                except (ValueError, TypeError):
                    return None

    if target_dt is None:
        target_dt = _dry_run_finished.get((coord_dir, clean_name))

    if target_dt is None:
        return False

    if started_at is None:
        return False

    if target_dt.tzinfo is None:
        target_dt = target_dt.replace(tzinfo=timezone.utc)
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=timezone.utc)

    return started_at.astimezone(timezone.utc) <= target_dt.astimezone(timezone.utc)


# A repository that sets status.showUntrackedFiles=no would hide an untracked
# file, and the rule would then reclaim a worktree whose only copy it is.
# Passed through the environment so the command line stays the same.
STATUS_ENV_OVERRIDES = {
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "status.showUntrackedFiles",
    "GIT_CONFIG_VALUE_0": "normal",
}


def _worktree_status(path: Path, include_ignored: bool = True) -> tuple[bool, bool, list[tuple[str, bool]]]:
    """(readable, has changes, ignored entries as (path, is_directory)). Ignored directories stay collapsed.

    ``include_ignored=False`` skips the ignored listing, the expensive part on a
    large node_modules; the ignored list is then empty (#1580).
    """
    args = ["git", "-C", str(path), "status", "--porcelain", "-z"]
    if include_ignored:
        args.insert(-1, "--ignored")
    try:
        res = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_SECONDS,
            check=False,
            env={**os.environ, **STATUS_ENV_OVERRIDES},
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, False, []
    if res.returncode != 0:
        return False, False, []
    dirty = False
    ignored: list[tuple[str, bool]] = []
    for entry in res.stdout.split("\0"):
        if not entry:
            continue
        if not entry.startswith("!! "):
            dirty = True
            continue
        text = entry[3:]
        ignored.append((text.rstrip("/"), text.endswith("/")))
    return True, dirty, ignored


def _ignored_entries(path: Path) -> list[tuple[str, bool]] | None:
    """Ignored entries as (path, is_directory), ignored directories collapsed and never entered; None when git cannot say (#1580).

    The same list ``git status --ignored`` prints, without the status walk that
    descends into a large node_modules.
    """
    try:
        res = subprocess.run(
            ["git", "-C", str(path), "ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory"],
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    return [(text.rstrip("/"), text.endswith("/")) for text in res.stdout.split("\0") if text]


def _declaration_refusal(line: str) -> str | None:
    """Why a declaration line may not declare anything, or None when it may (#1578)."""
    if line.startswith(("/", "~")) or os.path.isabs(line):
        return "absolute path or home path"
    segments = [segment for segment in line.split("/") if segment not in ("", ".")]
    if not segments:
        return "no path"
    if ".." in segments:
        return "leaves the checkout"
    if any(segment in DECLARATION_PROTECTED_NAMES for segment in segments):
        return "names .git or .scratch"
    if all(set(segment) <= set("*?[]!") for segment in segments):
        return "matches everything"
    return None


def read_declaration(repo: Path) -> tuple[list[tuple[str, ...]], list[tuple[str, str]]]:
    """The main checkout's ``.lead-rebuildable`` as (patterns, refused lines) (#1578).

    Each pattern is a tuple of path segments relative to the checkout root; a
    segment is an fnmatch glob that never crosses ``/``. ``refused`` lists
    ``(line, reason)`` for lines that must not declare anything. A missing,
    unreadable or non-regular file declares nothing. Only ``repo`` (the main
    checkout) is read, never the file in a worktree.
    """
    declaration = repo / REBUILDABLE_DECLARATION
    try:
        if declaration.is_symlink() or not declaration.is_file():
            return [], []
        text = declaration.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return [], []
    patterns: list[tuple[str, ...]] = []
    refused: list[tuple[str, str]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        reason = _declaration_refusal(line)
        if reason is not None:
            refused.append((line, reason))
            continue
        patterns.append(tuple(segment for segment in line.split("/") if segment not in ("", ".")))
    return patterns, refused


def _declared(entry: str, patterns: Iterable[tuple[str, ...]]) -> bool:
    """Is this ignored entry, or a directory above it, matched by a declared pattern?"""
    parts = Path(entry).parts
    if any(part in DECLARATION_PROTECTED_NAMES for part in parts):
        return False
    for pattern in patterns:
        if len(parts) >= len(pattern) and all(
            fnmatch.fnmatchcase(part, segment) for part, segment in zip(parts, pattern)
        ):
            return True
    return False


def _rebuildable_ignored(
    path: Path,
    repo: Path,
    entry: str,
    is_dir: bool,
    declared: Iterable[tuple[str, ...]] = (),
) -> bool:
    name = Path(entry).name
    if any(fnmatch.fnmatchcase(name, pattern) for pattern in REBUILDABLE_IGNORED_NAMES):
        return True
    if _declared(entry, declared):
        return True
    parts = Path(entry).parts
    if "project.inlang" in parts[:-1]:
        return True
    if "playwright-report" in parts or "blob-report" in parts:
        return True
    if any(parts[i : i + 2] == ("e2e", "results") for i in range(len(parts) - 1)):
        return True
    if is_dir:
        return False
    # A copied config file identical to the main checkout's copy rebuilds nothing, but loses nothing either.
    worktree_file = path / entry
    main_file = repo / entry
    if worktree_file.is_symlink() or main_file.is_symlink():
        return False
    if not worktree_file.is_file() or not main_file.is_file():
        return False
    try:
        return filecmp.cmp(worktree_file, main_file, shallow=False)
    except OSError:
        return False


def _git_stdout(
    cmd: list[str], env: dict[str, str] | None = None, ok: tuple[int, ...] = (0,)
) -> tuple[int, str] | None:
    """(exit code, stdout) when git ran and exited with one of `ok`; None when it could not run or failed."""
    try:
        res = subprocess.run(
            cmd, capture_output=True, text=True, timeout=GH_TIMEOUT_SECONDS, check=False, env=env
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode not in ok:
        return None
    return res.returncode, res.stdout


def clean_merge(repo: Path, commit: str) -> bool | None:
    """True when merging <commit>'s two parents again gives exactly <commit>'s tree; None when git cannot say.

    A merge that git reproduces with no conflict and no difference carries
    nothing of its own: the parents are still there and it rebuilds as it was.
    False means the merge holds work that is not in its parents: a conflict
    resolved by hand, a change made while merging, or a conflict that
    `merge-tree` reports even though the tree came out the same. A merge with
    more than two parents is always False.

    `merge-tree --write-tree` writes the merged trees as objects. They go to a
    temporary object directory that sees the repository's objects only as
    alternates, and the directory is removed afterwards, so the repository
    gains no object. The repository's objects live under `--git-common-dir`:
    a review directory's own `--git-dir` is `.git/worktrees/<name>`, which
    holds none. Other callers (the board) read the same answer from here.
    """
    repo = Path(repo)
    parents = _git_stdout(["git", "-C", str(repo), "rev-list", "--parents", "-n", "1", commit])
    if parents is None:
        return None
    fields = parents[1].split()
    if len(fields) < 3:
        # One parent or none: not a merge, so there is nothing to merge again.
        return None
    if len(fields) > 3:
        return False
    first, second = fields[1], fields[2]
    tree = _git_stdout(["git", "-C", str(repo), "rev-parse", "--verify", f"{commit}^{{tree}}"])
    common = _git_stdout(["git", "-C", str(repo), "rev-parse", "--git-common-dir"])
    if tree is None or common is None:
        return None
    common_dir = Path(common[1].strip())
    if not common_dir.is_absolute():
        common_dir = repo / common_dir
    try:
        scratch = tempfile.mkdtemp(prefix="reclaim-merge-objects-")
    except OSError:
        return None
    try:
        alternates = [str(common_dir / "objects")]
        inherited = os.environ.get("GIT_ALTERNATE_OBJECT_DIRECTORIES")
        if inherited:
            alternates.append(inherited)
        env = {
            **os.environ,
            "GIT_OBJECT_DIRECTORY": scratch,
            "GIT_ALTERNATE_OBJECT_DIRECTORIES": os.pathsep.join(alternates),
        }
        merged = _git_stdout(
            ["git", "-C", str(repo), "merge-tree", "--write-tree", first, second], env=env, ok=(0, 1)
        )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if merged is None:
        return None
    code, out = merged
    if code != 0:
        return False
    lines = out.splitlines()
    if not lines:
        return None
    return lines[0].strip() == tree[1].strip()


def _commits_outside(path: Path, heads: Iterable[str], target: str) -> int | None:
    """How many commits HEAD has that no origin ref and no merged PR head holds. None when git cannot say.

    With a merged PR head, the head is what the squash merge landed, so the
    non-merge commits after it each count, and so does each merge after it
    that holds work of its own. A merge of the target that `clean_merge`
    reproduces exactly (same tree, no conflict) is not work to protect: the PR
    head and the target are both still there, and it can be rebuilt. A merge
    with a conflict resolved by hand, one that changed something while
    merging, and one with more than two parents are counted as one commit
    each. None when any step cannot be read, `merge-tree --write-tree`
    (git 2.38 or newer) included.
    Without a merged head, every commit that the target does not hold counts.
    """
    heads = list(heads)
    if heads:
        cmd = [
            "git", "-C", str(path), "rev-list", "--no-merges", "HEAD",
            "--not", *heads, "--remotes=origin",
        ]
    else:
        ref = _target_ref(path, target)
        if ref is None:
            return None
        cmd = ["git", "-C", str(path), "rev-list", "--count", "HEAD", "--not", ref, "--remotes=origin"]
    listed = _git_stdout(cmd)
    if listed is None:
        return None
    if not heads:
        try:
            return int(listed[1].strip())
        except ValueError:
            return None
    outside = len([line for line in listed[1].splitlines() if line.strip()])
    merges = _git_stdout(
        ["git", "-C", str(path), "rev-list", "--merges", "HEAD", "--not", *heads, "--remotes=origin"]
    )
    if merges is None:
        return None
    for commit in (line.strip() for line in merges[1].splitlines() if line.strip()):
        clean = clean_merge(path, commit)
        if clean is None:
            return None
        if not clean:
            outside += 1
    return outside


def _target_ref(path: Path, target: str) -> str | None:
    """origin/<target> when it resolves, else the local <target>, else None."""
    for candidate in (f"origin/{target}", target):
        try:
            res = subprocess.run(
                ["git", "-C", str(path), "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"],
                capture_output=True,
                text=True,
                timeout=GH_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if res.returncode == 0:
            return candidate
    return None


# ---------------------------------------------------------------------------
# #824: the shared pane helpers. cleanup.py and audit.py read these from here.
# ---------------------------------------------------------------------------

SHELL_NAMES = frozenset({
    "bash",
    "zsh",
    "sh",
    "fish",
    "-zsh",
    "-bash",
    "-sh",
    "csh",
    "tcsh",
})

CHARTER_PREFIX_RE = re.compile(r"^Worker prefix:\s*([a-z][a-z0-9]*)\b", re.MULTILINE)

LABEL_NAME_RE = re.compile(r"^([a-z][a-z0-9]*)-[a-z0-9]*[0-9][a-z0-9]*$")

TERMINAL_PREFIX_RE = re.compile(r"^([a-z][a-z0-9]*)-")

FAST_LANE_TAB_RE = re.compile(r"^([a-z][a-z0-9]*)-xfast$")

def find_repo(path: Path) -> Path | None:
    current = path if path.is_dir() else path.parent
    for candidate in (current, *current.parents):
        marker = candidate / ".git"
        if marker.is_dir():
            return candidate
        if not marker.is_file():
            continue
        main = find_main_checkout(candidate)
        if main is not None and (main / ".git").exists():
            return main
        project, _ = split_worktree_path(candidate)
        if project is not None:
            return project
    return None

def split_worktree_path(cwd: Path) -> tuple[Path | None, str]:
    """Return the project checkout and workspace from a worktree path."""
    parts = cwd.parts
    for index, part in enumerate(parts):
        if part == ".claude" and index + 2 < len(parts) and parts[index + 1] == "worktrees":
            return Path(*parts[:index]), parts[index + 2]
        if part.endswith("-wt") and index + 1 < len(parts):
            project = Path(*parts[:index]) / part[:-3]
            return project, parts[index + 1]
    return None, "unknown"

def find_main_checkout(worktree: Path) -> Path | None:
    git_marker = worktree / ".git"
    if git_marker.is_dir():
        return worktree
    if not git_marker.is_file():
        return None
    try:
        content = git_marker.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not content.startswith("gitdir:"):
        project, _ = split_worktree_path(worktree)
        return project or worktree
    git_dir = Path(content.split(":", 1)[1].strip())
    if not git_dir.is_absolute():
        git_dir = (worktree / git_dir).resolve()
    try:
        common = (git_dir / "commondir").read_text(encoding="utf-8").strip()
        common_path = Path(common)
        if not common_path.is_absolute():
            common_path = (git_dir / common_path).resolve()
        return common_path.parent
    except OSError:
        if git_dir.parent.name == "worktrees":
            return git_dir.parent.parent.parent
    return None

def coord_dir_for(repo: Path) -> Path:
    claude = repo / ".claude" / "coord"
    if claude.is_dir():
        return claude
    return repo / ".scratch" / "coord"

def workspace_repos(cwd: Path) -> list[Path]:
    """The repo that contains cwd plus its sibling checkouts, where lead charters live."""
    repo = find_repo(cwd)
    if repo is None:
        return []
    try:
        siblings = sorted(repo.parent.iterdir())
    except OSError:
        siblings = []
    repos = [repo]
    repos.extend(item for item in siblings if item != repo and (item / ".git").is_dir())
    return repos

def charter_prefixes(repos: list[Path]) -> dict[str, Path]:
    """Map each worker prefix a lead charter names to its repo; a prefix claimed twice is not guessed."""
    claims: dict[str, set[Path]] = {}
    for repo in repos:
        prefix = charter_prefix(repo)
        if prefix is not None:
            claims.setdefault(prefix, set()).add(repo)
    return {
        prefix: next(iter(owners))
        for prefix, owners in claims.items()
        if len(owners) == 1
    }

def charter_prefix(repo: Path) -> str | None:
    try:
        text = (coord_dir_for(repo) / "lead.md").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    match = CHARTER_PREFIX_RE.search(text)
    return match.group(1) if match else None

def lead_pane_ids(repos: list[Path]) -> set[str]:
    """Lead panes recorded in seat files, plus the caller's own pane."""
    found: set[str] = set()
    caller = os.environ.get("HERDR_PANE_ID", "").strip()
    if caller:
        found.add(caller)
    for repo in repos:
        path = coord_dir_for(repo) / "seat.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        pane_id = data.get("pane_id")
        if isinstance(pane_id, str) and pane_id.strip():
            found.add(pane_id.strip())
    return found

def looks_like_numbered_label(
    prefix: str | None,
    name: str,
    registered_prefixes: set[str],
) -> bool:
    """A worker-style name with a digit that is not a valid worker name, such as xyz-nlogo1."""
    match = LABEL_NAME_RE.fullmatch(name)
    return (
        match is not None
        and match.group(1) in registered_prefixes
        and (prefix is None or match.group(1) == prefix)
    )

def non_shell_foreground(pinfo: dict[str, Any]) -> list[dict[str, Any]]:
    shell_pid = pinfo.get("shell_pid")
    procs = pinfo.get("foreground_processes", [])
    if not isinstance(procs, list):
        return []
    active: list[dict[str, Any]] = []
    for proc in procs:
        if not isinstance(proc, dict):
            continue
        name = os.path.basename(str(proc.get("name") or "").strip())
        argv0 = os.path.basename(str(proc.get("argv0") or "").strip())
        if shell_pid is not None and proc.get("pid") == shell_pid:
            continue
        if name in SHELL_NAMES or argv0 in SHELL_NAMES:
            continue
        active.append(proc)
    return active

def background_child_count(
    shell_pid: int | None,
    pinfo: dict[str, Any],
    processes: list[dict[str, Any]] | None,
) -> int | None:
    """Children of the shell that are not already in its foreground list."""
    if processes is None or shell_pid is None:
        return None
    foreground: set[int] = set()
    procs = pinfo.get("foreground_processes", [])
    if isinstance(procs, list):
        for proc in procs:
            if not isinstance(proc, dict):
                continue
            pid = _pid(proc.get("pid"))
            if pid is not None:
                foreground.add(pid)
    count = 0
    for record in processes:
        if record.get("ppid") != shell_pid:
            continue
        pid = _pid(record.get("pid"))
        if pid is not None and pid in foreground:
            continue
        count += 1
    return count

def _pid(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


# ---------------------------------------------------------------------------
# #824: may a pane be closed? One rule for cleanup (closes) and audit (reports).
#
# pane_verdict answers for a pane that has an agent and for one that has none.
# First match wins; the numbers follow AUDIT.md and the #824 issue.
#   1  the pane is a lead pane (seat.json or $HERDR_PANE_ID): in-use lead-pane
#   2  tab label or agent name is <prefix>-xfast: in-use fast-lane
#   agent:
#   3  no issue in the name or tab label: a name under a registered prefix is
#      unsure no-issue; a name of another registered prefix (cleanup's --prefix
#      is the one it acts on) is unsure other-prefix; any other name is
#      in-use owner-session
#   5  an idle or done replaced (-old) worker: reclaim replaced
#   6a (#860, #2391) idle or done one-off worker: its name carries the role letter
#      of a planning (n), plan-review (p), research (s) or prod-evidence (e)
#      worker, and its issue has a comment whose first line is that role's
#      conclusion, written after the worker started: reclaim delivered. Judged
#      before rule 4, so a relay running on the same issue does not hold it. The
#      start is the earlier of the agent's process start (pane_started_at) and a
#      time a Herdr restart does not move: the dispatch time dispatch-<n>.json
#      records for this worker's name when it is later than the latest
#      conclusion, else the first record of its Claude session file, else the
#      creation time of its own worktree (named after the worker), which a second
#      round under the same name reuses. Otherwise (no start time, no such
#      comment, or an unreadable issue) the rules below decide
#   4  the relay file for the issue is running or pending: in-use
#   6  working, blocked, unknown: in-use (working and stalled: unsure stalled?)
#   7  idle or done: the issue verdict decides (reclaim, in-use, or unsure)
#   no agent:
#   8  process-info unreadable: unsure process-info-unreadable
#   9  a foreground process that is not a shell: in-use foreground-process
#  9a (#2017) the process table could not be read (background is None, which
#      also covers a pane with no shell pid): unsure process-table-unreadable.
#      Without the table nothing shows that no job runs, so the pane is kept
#  10  a background child of the shell: in-use background-job
#  11  the prefix is empty or not registered: unsure unregistered-prefix
#  12  the tab has more than one pane: unsure split-pane
#  13  a worker-named tab (<p>-<letter><n>) whose relay file names a running
#      pid: in-use relay-running (#867). The relay's own <p>-q<n> tab is judged
#      by its relay file too (#2016): a running pid is in-use relay-running, a
#      relay not merged with no pid is unsure relay-pending, a merged relay or
#      no relay file falls through, and a relay file with no repo is unsure
#      repo-not-readable
#  14  otherwise: reclaim empty-shell
# ---------------------------------------------------------------------------

PANE_OWNER_EVIDENCE = "owner-session"


@dataclass(frozen=True)
class PaneVerdict:
    """verdict is reclaim, in-use, or unsure. evidence names the rule that decided.

    ``issue`` is the issue an agent carries, if any. ``issue_evidence`` is the
    issue verdict's own evidence when the issue was judged. ``status`` is the
    agent's status, lowercased, or None for a pane with no agent.
    """

    verdict: str
    evidence: str
    issue: str | None = None
    issue_evidence: str | None = None
    status: str | None = None


def pane_verdict(
    *,
    pane_id: str,
    tab_label: str,
    agent: dict | None,
    prefix: str | None,
    registered: Iterable[str],
    lead_panes: Iterable[str],
    pane_count: int | None = None,
    pinfo: dict | None = None,
    background: int | None = None,
    stalled: bool = False,
    repo: Path | None = None,
    coord_dir: Path | None = None,
    gh: Gh | None = None,
    alive: Callable[[int], bool] | None = None,
    cwd: str | Path | None = None,
    started_at: Callable[[str], datetime | None] | None = None,
) -> PaneVerdict:
    """The one judgment on whether a pane may be closed. See the rule list above.

    ``prefix`` is the prefix the caller acts on (cleanup's --prefix), or None to
    judge every registered prefix (audit without --prefix). ``pinfo`` is the
    pane's process info, or None when it could not be read. ``background`` is
    the count of shell children that are not in the foreground, or None when the
    process table could not be read, which keeps the pane. ``stalled`` is true
    for a working agent whose screen has not changed for the stall window
    (audit computes it). ``cwd`` is
    the pane's working directory when the caller knows it; rule 0 also reads the
    agent's own cwd. ``started_at`` maps a pane id to when its agent started, or
    None when that cannot be read (#860); None means ``pane_started_at``.
    """
    registered_set = set(registered)
    label = str(tab_label or "").strip()
    pane = str(pane_id or "").strip()

    agent_name = str((agent or {}).get("name") or (agent or {}).get("label") or "").strip()
    # 0 (#859): a worker, terminal or tab the Owner asked to keep
    kept = owner_keep_verdict(coord_dir, names=(agent_name, label), paths=pane_paths(agent, cwd))
    if kept is not None:
        return PaneVerdict(*kept)

    # 1 and 2
    if pane and pane in set(lead_panes):
        return PaneVerdict("in-use", "lead-pane")
    if FAST_LANE_TAB_RE.fullmatch(label) or FAST_LANE_TAB_RE.fullmatch(agent_name):
        return PaneVerdict("in-use", "fast-lane")

    if agent is not None:
        return _agent_pane_verdict(
            agent=agent,
            agent_name=agent_name,
            label=label,
            prefix=prefix,
            registered=registered_set,
            repo=repo,
            coord_dir=coord_dir,
            stalled=stalled,
            gh=gh,
            alive=alive,
            pane_id=pane,
            started_at=started_at or pane_started_at,
            paths=pane_paths(agent, cwd),
        )
    return _empty_pane_verdict(
        label=label,
        prefix=prefix,
        registered=registered_set,
        pinfo=pinfo,
        background=background,
        pane_count=pane_count,
        repo=repo,
        coord_dir=coord_dir,
        gh=gh,
        alive=alive,
    )


def _agent_pane_verdict(
    *,
    agent: dict,
    agent_name: str,
    label: str,
    prefix: str | None,
    registered: set[str],
    repo: Path | None,
    coord_dir: Path | None,
    stalled: bool,
    gh: Gh | None,
    alive: Callable[[int], bool] | None,
    pane_id: str = "",
    started_at: Callable[[str], datetime | None] | None = None,
    paths: Iterable[Path] = (),
) -> PaneVerdict:
    status = str(agent.get("agent_status") or agent.get("status") or "unknown").strip().lower() or "unknown"
    allowed = allowed_prefixes(prefix, registered)

    issue: str | None = None
    # The agent's own name decides its issue; the tab label only stands in for a nameless agent.
    # Audit reads no tab labels, so both judges see the same name (#824).
    # A replaced (-old) name makes the worker replaced (#824 rule 5).
    replaced = False
    for text in ((agent_name,) if agent_name else (label,)):
        if not text:
            continue
        parsed = parse_name(text, allowed)
        if parsed is not None and parsed.kind == "replaced":
            replaced = True
        if parsed is not None and parsed.kind in AGENT_KINDS and issue is None:
            issue = parsed.number

    # 3: a name that is not an allowed worker name
    if issue is None:
        named = agent_name or label
        match = TERMINAL_PREFIX_RE.match(named)
        if match is not None and match.group(1) in registered:
            if prefix is not None and match.group(1) != prefix:
                return PaneVerdict("unsure", "other-prefix", status=status)
            pane_start = started_at(pane_id) if pane_id and started_at else None
            finished = lead_finished(coord_dir, named, pane_start)
            if finished is True:
                if status in {"idle", "done"}:
                    return PaneVerdict("reclaim", "lead-finished", status=status)
                return PaneVerdict("in-use", status, status=status)
            if finished is None:
                return PaneVerdict("unsure", "finished-unreadable", status=status)
            return PaneVerdict("unsure", "no-issue", status=status)
        return PaneVerdict("in-use", PANE_OWNER_EVIDENCE, status=status)

    if repo is None:
        return PaneVerdict("unsure", "repo-not-readable", issue, status=status)

    # 5: a replaced worker that is idle or done is reclaimed, whatever its relay says
    if replaced and status in {"idle", "done"}:
        return PaneVerdict("reclaim", "replaced", issue, status=status)

    # 6a (#860, #2391): a one-off worker whose conclusion is on its issue, written after it started, has
    # delivered. Before rule 4: a relay on the same issue holds only its own workers, not a one-off window.
    if (
        agent_name
        and status in {"idle", "done"}
        and _conclusion_delivered(
            agent_name=agent_name,
            issue=issue,
            pane_id=pane_id,
            prefixes=allowed,
            repo=repo,
            gh=gh,
            started_at=started_at,
            paths=paths,
            coord_dir=coord_dir,
        )
    ):
        return PaneVerdict("reclaim", CONCLUSION_DELIVERED, issue, CONCLUSION_DELIVERED, status)

    # 4: a relay file holds its worker until the relay merges or its process exits
    if coord_dir is not None and (coord_dir / f"relay-{issue}.json").is_file():
        relay = judge(issue=issue, repo=repo, coord_dir=coord_dir, gh=gh, alive=alive)
        if relay.evidence in {"relay-running", "relay-pending"}:
            return PaneVerdict("in-use", relay.evidence, issue, relay.evidence, status)

    # 6
    if status in {"working", "blocked", "unknown"}:
        if status == "working" and stalled:
            return PaneVerdict("unsure", "stalled?=true", issue, status=status)
        return PaneVerdict("in-use", status, issue, status=status)
    if status not in {"idle", "done"}:
        return PaneVerdict("in-use", status, issue, status=status)

    # 7: the issue verdict decides
    judged = judge(issue=issue, repo=repo, coord_dir=coord_dir, gh=gh, alive=alive)
    if judged.finished is True:
        return PaneVerdict("reclaim", status, issue, judged.evidence, status)
    if judged.finished is False:
        shown = "issue-open" if judged.evidence == "OPEN" else judged.evidence
        return PaneVerdict("in-use", shown, issue, judged.evidence, status)
    return PaneVerdict("unsure", judged.evidence, issue, judged.evidence, status)


def _empty_pane_verdict(
    *,
    label: str,
    prefix: str | None,
    registered: set[str],
    pinfo: dict | None,
    background: int | None,
    pane_count: int | None,
    repo: Path | None = None,
    coord_dir: Path | None = None,
    gh: Gh | None = None,
    alive: Callable[[int], bool] | None = None,
) -> PaneVerdict:
    # 8 to 14, with 9a between 9 and 10
    if pinfo is None:
        return PaneVerdict("unsure", "process-info-unreadable")
    if non_shell_foreground(pinfo):
        return PaneVerdict("in-use", "foreground-process")
    # 9a (#2017): no process table, so no proof that nothing runs in the shell
    if background is None:
        return PaneVerdict("unsure", "process-table-unreadable")
    if background > 0:
        return PaneVerdict("in-use", "background-job")
    match = TERMINAL_PREFIX_RE.match(label)
    raw_prefix = match.group(1) if match is not None else ""
    if not raw_prefix or raw_prefix not in registered:
        return PaneVerdict("unsure", "unregistered-prefix")
    if pane_count is not None and pane_count > 1:
        return PaneVerdict("unsure", "split-pane")
    # 13
    waiting = _waiting_relay_verdict(
        label=label,
        prefix=prefix,
        registered=registered,
        repo=repo,
        coord_dir=coord_dir,
        gh=gh,
        alive=alive,
    )
    if waiting is not None:
        return waiting
    return PaneVerdict("reclaim", "empty-shell")


def _waiting_relay_verdict(
    *,
    label: str,
    prefix: str | None,
    registered: set[str],
    repo: Path | None,
    coord_dir: Path | None,
    gh: Gh | None,
    alive: Callable[[int], bool] | None,
) -> PaneVerdict | None:
    """#867, #2016: a worker or relay tab with no agent, judged by its relay file.

    A relay makes its worker's tab before dispatch has a free slot, so the tab
    holds only a shell for a while. The relay file for its issue decides, the
    same way rule 4 does for a worker with an agent. The relay's own <p>-q<n>
    tab is judged the same way, and a relay that is not merged with no live pid
    is unsure (relay-pending), so the tab is never reclaimed under it. None
    means this rule does not apply.
    """
    if coord_dir is None:
        return None
    parsed = parse_name(label, allowed_prefixes(prefix, registered))
    if parsed is None or parsed.kind not in {"worker", "relay"}:
        return None
    if not (coord_dir / f"relay-{parsed.number}.json").is_file():
        return None
    if repo is None:
        return PaneVerdict("unsure", "repo-not-readable", parsed.number)
    relay = judge(issue=parsed.number, repo=repo, coord_dir=coord_dir, gh=gh, alive=alive)
    if relay.evidence == "relay-running":
        return PaneVerdict("in-use", "relay-running", parsed.number, relay.evidence)
    if parsed.kind == "relay" and relay.evidence == "relay-pending":
        # #2016: the relay's own window while its relay has not merged and its pid is gone.
        return PaneVerdict("unsure", "relay-pending", parsed.number, relay.evidence)
    return None


# ---------------------------------------------------------------------------
# #860: a one-off worker that has delivered its conclusion is reclaimed.
#
# Rule 6a of pane_verdict. The worker's name carries a role letter (roles.json),
# and its issue has a comment whose first line is that role's conclusion, written
# after the worker started. Any other case falls through to rules 4, 6 and 7.
# The start is the earlier of the agent's process start and a reading a Herdr
# restart does not move (#2391): see _steady_started_at.
# ---------------------------------------------------------------------------

CONCLUSION_DELIVERED = "delivered"
# Role letter -> the first lines that conclude that role (the briefs' Final action).
# The letters are roles.json's: plan n, plan-review p, research s, prod-evidence e.
CONCLUSION_FIRST_LINES: dict[str, tuple[str, ...]] = {
    "n": ("PLAN DONE", "BLOCKED"),
    "p": ("REVIEW PASS", "REVIEW FAIL", "BLOCKED"),
    "s": ("RESEARCH DONE", "BLOCKED"),
    "e": ("EVIDENCE DONE", "BLOCKED"),
}
ONE_OFF_LETTER_RE = re.compile(rf"^[a-z][a-z0-9]*-([a-z])[0-9]+{WORKER_SUFFIX}$")
PANE_TIMEOUT_SECONDS = 30


def _conclusion_letter(name: str, prefixes: Iterable[str]) -> str | None:
    """The role letter of a worker name that carries a conclusion role, or None."""
    parsed = parse_name(name, prefixes)
    if parsed is None or parsed.kind != "worker":
        return None
    match = ONE_OFF_LETTER_RE.fullmatch(name)
    if match is None or match.group(1) not in CONCLUSION_FIRST_LINES:
        return None
    return match.group(1)


def _first_line(body: object) -> str:
    text = str(body or "").strip()
    return text.splitlines()[0].strip() if text else ""


def _is_conclusion(body: object, tokens: Iterable[str]) -> bool:
    first = _first_line(body)
    return any(first == token or first.startswith(token + " ") for token in tokens)


def _created_after(value: object, started: datetime) -> bool:
    try:
        created = datetime.fromisoformat(str(value or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return False
    return created > started


def issue_comments(issue: str, repo: Path, gh: Gh | None = None) -> list[dict] | None:
    """Every comment on issue, or None when gh could not say. Looked up once per run."""
    issue = str(issue)
    run = gh if gh is not None else _run_gh
    key = (_resolved(repo), issue)
    return _memo(_comment_lists, key, lambda: _query_comments(issue, repo, run))


def _query_comments(issue: str, repo: Path, run: Gh) -> list[dict] | None:
    res = _call(run, ["gh", "issue", "view", issue, "--json", "comments"], repo)
    if res is None or res.returncode != 0:
        return None
    data = _json_object(res.stdout)
    if data is None or not isinstance(data.get("comments"), list):
        return None
    return [item for item in data["comments"] if isinstance(item, dict)]


def pid_started_at(pid: int) -> datetime | None:
    """Read the start time of a process via ps -o lstart= -p <pid>."""
    if pid <= 0:
        return None
    try:
        res = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=PANE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    try:
        return datetime.strptime(" ".join(res.stdout.split()), "%a %b %d %H:%M:%S %Y").astimezone()
    except ValueError:
        return None


def pane_started_at(pane_id: str) -> datetime | None:
    """When the agent in pane_id started (#860, #881): foreground process or shell pid, read from ps.

    None when herdr or ps cannot say. A restarted agent (claude --resume, or
    every agent after a Herdr restart) starts later than its conclusion; rule 6a
    then goes by a reading a restart does not move (#2391, _steady_started_at).
    """
    pinfo = _herdr_process_info(pane_id)
    if pinfo is None:
        return None
    pid = next((_pid(proc.get("pid")) for proc in non_shell_foreground(pinfo) if _pid(proc.get("pid")) is not None), None)
    if pid is None:
        pid = _pid(pinfo.get("shell_pid"))
    if pid is None:
        return None
    return pid_started_at(pid)


def _herdr_process_info(pane_id: str) -> dict | None:
    return pane_round_memo(("info", pane_id), lambda: _read_herdr_process_info(pane_id))


def _read_herdr_process_info(pane_id: str) -> dict | None:
    try:
        res = subprocess.run(
            ["herdr", "pane", "process-info", "--pane", pane_id],
            capture_output=True,
            text=True,
            timeout=PANE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    data = _json_object(res.stdout)
    if data is None:
        return None
    result = data.get("result")
    if isinstance(result, dict):
        data = result.get("process_info", result)
    return data if isinstance(data, dict) else None


def _conclusion_delivered(
    *,
    agent_name: str,
    issue: str,
    pane_id: str,
    prefixes: Iterable[str],
    repo: Path | None,
    gh: Gh | None,
    started_at: Callable[[str], datetime | None] | None,
    paths: Iterable[Path] = (),
    coord_dir: Path | None = None,
) -> bool:
    if repo is None or _conclusion_letter(agent_name, prefixes) is None:
        return False
    letter = _conclusion_letter(agent_name, prefixes)
    comments = issue_comments(issue, repo, gh)
    if not comments:
        return False
    matching = [item for item in comments if _is_conclusion(item.get("body"), CONCLUSION_FIRST_LINES[letter])]
    if not matching:
        return False
    process = (started_at or pane_started_at)(pane_id)
    if process is not None and any(_created_after(item.get("createdAt"), process) for item in matching):
        return True  # the earlier of the two starts can only be earlier still
    steady = _steady_started_at(agent_name, issue, coord_dir, paths, matching)
    known = [moment for moment in (process, steady) if moment is not None]
    if not known:
        return False
    started = min(known)
    return any(_created_after(item.get("createdAt"), started) for item in matching)


def _steady_started_at(
    agent_name: str, issue: str, coord_dir: Path | None, paths: Iterable[Path], conclusions: list[dict]
) -> datetime | None:
    """A start time a Herdr restart does not move (#2391), first readable of three, or None.

    1. The dispatch record names this worker with a time later than the latest
       conclusion: this round has not delivered yet. An older record may still be
       the earlier round's (roles.py rewrites it only after the new window works).
    2. The first record of the worker's Claude session (claude --resume after a
       Herdr restart keeps the session; a new window under the same name is a new one).
       Looked up only for a pane with a known working directory. When herdr names a
       session but its file has no timestamped record yet (a new window before its
       first prompt), there is no such time: None, so the window is kept.
    3. Only with no session id, the creation of its own worktree. A later round
       under the same name reuses it, so a round with no record and no session id
       (agy) may be taken for delivered; AUDIT.md lists this limit.
    """
    paths = list(paths)
    dispatched = _dispatched_at(agent_name, issue, coord_dir)
    times = [_comment_time(item.get("createdAt")) for item in conclusions]
    latest = max((moment for moment in times if moment is not None), default=None)
    if dispatched is not None and latest is not None and dispatched > latest:
        return dispatched
    session = _herdr_agent_session(agent_name) if paths else None
    if session:
        return _session_started_at(session, paths)
    return _own_worktree_started_at(agent_name, paths)


def _comment_time(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value or "").strip().replace("Z", "+00:00"))
    except ValueError:
        return None


def _session_started_at(session: str, paths: Iterable[Path]) -> datetime | None:
    """The first timestamped record of the Claude session file for session (#2391), or None.

    The session id is `agent_session.value` from `herdr agent get <name>`; the file
    is <claude config>/projects/<cwd with every non-alphanumeric as ->/<id>.jsonl,
    found by its id in any project folder when the cwd does not lead to it.
    """
    if not re.fullmatch(r"[A-Za-z0-9._-]+", session) or session.startswith("."):
        return None
    projects = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / "projects"
    candidates = [projects / re.sub(r"[^A-Za-z0-9]", "-", str(path)) / f"{session}.jsonl" for path in paths]
    for path in [*candidates, *sorted(projects.glob(f"*/{session}.jsonl"))]:
        try:
            with path.open(encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    record = _json_object(line)
                    if record is None or not isinstance(record.get("timestamp"), str):
                        continue
                    moment = _comment_time(record["timestamp"])
                    if moment is None:
                        break
                    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)
        except OSError:
            continue
    return None


def _herdr_agent_session(agent_name: str) -> str | None:
    return pane_round_memo(("session", agent_name), lambda: _read_herdr_agent_session(agent_name))


def _read_herdr_agent_session(agent_name: str) -> str | None:
    try:
        res = subprocess.run(
            ["herdr", "agent", "get", agent_name],
            capture_output=True,
            text=True,
            timeout=PANE_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    data = _json_object(res.stdout)
    if data is None:
        return None
    result = data.get("result")
    agent = (result if isinstance(result, dict) else data).get("agent")
    if not isinstance(agent, dict):
        return None
    session = agent.get("agent_session")
    if isinstance(session, dict):
        session = session.get("value")
    return str(session).strip() if isinstance(session, str) and session.strip() else None


def _dispatched_at(agent_name: str, issue: str, coord_dir: Path | None) -> datetime | None:
    """When dispatch-<issue>.json says the worker named agent_name was dispatched (#1692, #2391), or None.

    roles.py rewrites a role's entry on every dispatch, so a second round under the
    same name carries the second round's time, and a Herdr restart does not touch it.
    It keeps one worker per role, so a parallel review (--tag <n>b, <n>c) is named
    only by the last one dispatched.
    """
    if coord_dir is None:
        return None
    try:
        data = json.loads((coord_dir / f"dispatch-{issue}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    workers = data.get("workers")
    dispatched = data.get("dispatched_at")
    if not isinstance(workers, dict) or not isinstance(dispatched, dict):
        return None
    for role, worker in workers.items():
        if isinstance(worker, dict) and worker.get("name") == agent_name:
            try:
                moment = datetime.fromisoformat(str(dispatched.get(role) or "").strip().replace("Z", "+00:00"))
            except ValueError:
                return None
            return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)
    return None


def _own_worktree_started_at(agent_name: str, paths: Iterable[Path]) -> datetime | None:
    """When the worker's own worktree was created (#2391), or None.

    Only a linked worktree (its .git is a file) whose directory carries the
    worker's name counts: the main checkout or another worker's worktree is
    older than this worker and would make an earlier round's conclusion look new.
    Linux has no birth time here, so this is the directory's ctime, which adding
    or removing a top-level file moves later: the worker is then kept, the safe way.
    """
    for path in paths:
        if path.name == agent_name and (path / ".git").is_file():
            created = worktree_started_at(path)
            if created is not None:
                return created
    return None


# ---------------------------------------------------------------------------
# #825: containers and processes each follow one rule. cleanup stops or removes
# only what these return "reclaim" for; audit reports the same answers.
# Worker-process names live here because cleanup imports this module, not the
# other way round.
# ---------------------------------------------------------------------------

DATABASE_CONTAINER_RE = re.compile(
    r"(?:^|[-_])(?:db|database|mariadb|mongo|mongodb|mysql|pg|postgres|postgresql|redis)"
    r"(?:$|[-_])",
    re.IGNORECASE,
)

WORKER_PROCESS_NAMES = frozenset({
    "python",
    "node",
    "npm",
    "npx",
    "pnpm",
    "bun",
    "deno",
    "vite",
    "workerd",
    "wrangler",
    "esbuild",
    "sh",
    "bash",
    "zsh",
    "tail",
    "sleep",
    "grep",
    "ugrep",
    "egrep",
    "fgrep",
    "playwright",
    "chrome",
    "chromium",
    "google-chrome",
    "chrome-headless-shell",
    "headless_shell",
})


def command_name(command_line: str) -> str:
    """Return the executable name from a process command line."""
    try:
        parts = shlex.split(command_line)
    except ValueError:
        parts = command_line.split()
    if not parts:
        return ""
    return Path(parts[0]).name.lower()


def worker_name(command_line: str) -> str:
    """Return the worker executable name, including paths with spaces."""
    try:
        parts = shlex.split(command_line)
    except ValueError:
        parts = command_line.split()
    if not parts:
        return ""
    executable = parts[0].strip("\"'")
    name = Path(executable).name.lower()
    if is_worker_name(name):
        return name
    if not executable.startswith("/"):
        return ""

    # A macOS app executable path can contain spaces. Extend only through
    # that leading path, never through later arguments.
    candidate = executable
    for part in parts[1:]:
        if part.startswith(("/", "-")):
            break
        candidate = f"{candidate} {part}"
        if ".app/Contents/MacOS/" not in candidate:
            continue
        name = Path(candidate).name.lower()
        if is_worker_name(name):
            return name
    return ""


def is_worker_name(name: str) -> bool:
    return bool(name) and (
        name in WORKER_PROCESS_NAMES
        or name.startswith(("python", "chrome", "chromium"))
        or name.startswith("google chrome")
    )


def is_worker_process(command_line: str) -> bool:
    return bool(worker_name(command_line))


def is_pane_shell(command_line: str) -> bool:
    """A pane's own login shell; herdr ends it with the tab, so it is not reported."""
    name = Path(command_line.split(None, 1)[0]).name.lstrip("-").lower() if command_line.strip() else ""
    return name in {"sh", "bash", "zsh", "fish", "dash"}


def port_connections(port: str) -> int | None:
    """Established connections on one port, or None when lsof could not say."""
    try:
        result = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:ESTABLISHED", "-F", "pn"],
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode not in (0, 1):
        return None
    return sum(1 for line in result.stdout.splitlines() if line.startswith("n"))


def listening_ports_of(pid: int) -> list[str] | None:
    """The TCP ports one process listens on, or None when lsof could not say."""
    try:
        result = subprocess.run(
            ["lsof", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-F", "pn"],
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode not in (0, 1):
        return None
    ports: list[str] = []
    current_pid: int | None = None
    for line in result.stdout.splitlines():
        if line.startswith("p"):
            try:
                current_pid = int(line[1:])
            except ValueError:
                current_pid = None
            continue
        if not line.startswith("n"):
            continue
        if current_pid is not None and current_pid != pid:
            continue
        match = re.search(r":([0-9]+)(?:$| )", line[1:])
        if match and match.group(1) not in ports:
            ports.append(match.group(1))
    return ports


def group_connections(
    group_pids: Iterable[int],
    ports: Iterable[str] | None = None,
) -> int | None:
    """Established external connections on all ports listened to by the group.

    A connection counts as intra-group only when its remote endpoint is exactly
    a local socket of a PID within the group. All other connections (including
    single server sockets with non-local remote addresses, or clients outside
    the group) count as external (#882).
    """
    pids = {int(p) for p in group_pids}
    if not pids:
        return 0
    all_ports: list[str] = []
    if ports is not None:
        all_ports = [str(p) for p in ports if str(p)]
    else:
        for pid in pids:
            p_list = listening_ports_of(pid)
            if p_list is None:
                return None
            for port in p_list:
                if port not in all_ports:
                    all_ports.append(port)
    if not all_ports:
        return 0

    external_connections: set[frozenset[str]] = set()

    for port in all_ports:
        try:
            result = subprocess.run(
                ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:ESTABLISHED", "-F", "pn"],
                capture_output=True,
                text=True,
                timeout=GH_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if result.returncode not in (0, 1):
            return None

        current_pid: int | None = None
        reported_entries: list[tuple[int | None, str, str]] = []
        group_local_sockets: set[str] = set()

        for line in result.stdout.splitlines():
            if not line:
                continue
            if line.startswith("p"):
                try:
                    current_pid = int(line[1:])
                except ValueError:
                    current_pid = None
            elif line.startswith("n") and "->" in line:
                content = line[1:].strip()
                parts = content.split("->", 1)
                if len(parts) == 2:
                    local_ep, remote_ep = parts[0].strip(), parts[1].strip()
                    reported_entries.append((current_pid, local_ep, remote_ep))
                    if current_pid is not None and current_pid in pids:
                        group_local_sockets.add(local_ep)

        seen_pairs: set[frozenset[str]] = set()
        for cur_p, local_ep, remote_ep in reported_entries:
            pair = frozenset([local_ep, remote_ep])
            if pair in seen_pairs:
                continue
            seen_pairs.add(pair)

            if remote_ep in group_local_sockets and local_ep in group_local_sockets:
                continue

            external_connections.add(pair)

    return len(external_connections)


def process_connections(pid: int, group_pids: Iterable[int] | None = None) -> int | None:
    """Established external connections for this process or its group (#882)."""
    pids = set(group_pids) if group_pids is not None else {pid}
    return group_connections(pids)


def parse_etime_seconds(etime_str: str) -> int:
    """Convert ps etime ([[dd-]hh:]mm:ss) into elapsed seconds."""
    s = str(etime_str or "").strip()
    if not s:
        return 0
    days = 0
    if "-" in s:
        d_str, s = s.split("-", 1)
        try:
            days = int(d_str)
        except ValueError:
            days = 0
    parts = s.split(":")
    try:
        if len(parts) == 3:
            h, m, sec = int(parts[0]), int(parts[1]), int(parts[2])
        elif len(parts) == 2:
            h, m, sec = 0, int(parts[0]), int(parts[1])
        elif len(parts) == 1:
            h, m, sec = 0, 0, int(parts[0])
        else:
            return 0
    except ValueError:
        return 0
    return days * 86400 + h * 3600 + m * 60 + sec


def process_records() -> list[dict[str, Any]] | None:
    """Read visible process table with pid, ppid, pgid, etime, command (#882)."""
    try:
        result = subprocess.run(
            ["ps", "-ax", "-o", "pid=,ppid=,pgid=,etime=,command="],
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    records: list[dict[str, Any]] = []
    for line in result.stdout.splitlines():
        raw_parts = line.strip().split()
        if len(raw_parts) < 4:
            continue
        try:
            pid = int(raw_parts[0])
            ppid = int(raw_parts[1])
        except ValueError:
            continue

        is_5_col = False
        try:
            val = int(raw_parts[2])
            if len(raw_parts) >= 5 and (":" in raw_parts[3] or "-" in raw_parts[3] or raw_parts[3].isdigit()):
                is_5_col = True
        except ValueError:
            is_5_col = False

        if is_5_col:
            parts = line.strip().split(None, 4)
            pgid = int(parts[2])
            etime = parts[3]
            cmd = parts[4] if len(parts) > 4 else ""
        else:
            parts = line.strip().split(None, 3)
            pgid = pid
            etime = parts[2]
            cmd = parts[3] if len(parts) > 3 else ""

        records.append({
            "pid": pid,
            "ppid": ppid,
            "pgid": pgid,
            "elapsed": etime,
            "etime": etime,
            "command": cmd,
        })
    return records


def _path_matches_key(path: Path, key: str) -> bool:
    """Check if a worktree path's encoding matches a session draft directory key (#882)."""
    enc_1 = str(path.resolve()).replace(os.sep, "-")
    enc_2 = str(path).replace(os.sep, "-")
    return key == enc_1 or key == enc_2


def _candidate_worktrees(
    worktree_root: Path | None = None,
    repo: Path | None = None,
    registered: Iterable[Path] | None = None,
    candidate_paths: Iterable[Path | None] | None = None,
) -> list[Path]:
    """Candidate worktrees that may match a process group (#882)."""
    candidates: list[Path] = []
    seen: set[str] = set()

    def add(p: Path | None) -> None:
        if p is None:
            return
        try:
            resolved_p = _resolve(p)
            key = str(resolved_p)
        except OSError:
            resolved_p = p
            key = str(p)
        if key in seen:
            return
        # Candidate worktrees exclude main checkouts (#882)
        if repo is not None:
            try:
                if resolved_p == _resolve(repo):
                    return
            except OSError:
                if p == repo:
                    return
        try:
            if (resolved_p / ".git").is_dir():
                return
        except OSError:
            pass
        seen.add(key)
        candidates.append(p)

    if registered is not None:
        for p in registered:
            add(Path(p))
    elif repo is not None:
        records = worktree_records(repo)
        if records:
            for rec in records:
                add(rec.get("path"))

    if worktree_root is not None and worktree_root.is_dir():
        for child in worktree_root.iterdir():
            if child.is_dir() and not child.is_symlink():
                add(child)

    if not candidates:
        try:
            repos = workspace_repos(Path.cwd())
            for r in repos:
                recs = worktree_records(r)
                if recs:
                    for rec in recs:
                        cand_path = rec.get("path")
                        if cand_path is not None:
                            try:
                                if _resolve(cand_path) == _resolve(r):
                                    continue
                            except OSError:
                                if cand_path == r:
                                    continue
                        add(cand_path)
                wt_root = r.parent / f"{r.name}-wt"
                if wt_root.is_dir():
                    for child in wt_root.iterdir():
                        if child.is_dir() and not child.is_symlink():
                            add(child)
        except Exception:
            pass

    if candidate_paths:
        for cp in candidate_paths:
            if cp is None:
                continue
            try:
                proj, ws = split_worktree_path(cp)
                if proj is not None and ws and ws != "unknown":
                    wt = proj.parent / f"{proj.name}-wt" / ws
                    add(wt)
                git_marker = cp / ".git"
                if git_marker.is_file():
                    add(cp)
            except Exception:
                pass

    return candidates


def default_draft_roots() -> list[Path]:
    uid = os.getuid()
    roots = [
        Path(f"/private/tmp/claude-{uid}"),
        Path(f"/tmp/claude-{uid}"),
        Path(tempfile.gettempdir()) / f"claude-{uid}",
    ]
    env_root = os.environ.get("LEAD_DRAFT_ROOT")
    if env_root:
        roots.insert(0, Path(env_root))
    return roots


@dataclass(frozen=True)
class ProcessGroup:
    pgid: int
    leader_pid: int
    leader: dict[str, Any]
    members: list[dict[str, Any]]
    worktree_dir: Path | None
    workspace: str | None
    ambiguous: bool
    draft_key: str | None = None


def _is_systemd_user_manager(command: str) -> bool:
    """True when a process command is a systemd user manager (#988).

    Matches by the executable's file name and the `--user` argument, never by
    a fixed path: distributions install it under /usr/lib or /lib.
    """
    argv = command.split()
    if not argv:
        return False
    return os.path.basename(argv[0]) == "systemd" and "--user" in argv[1:]


def is_systemd_user_manager_pid(
    pid: int | None,
    processes: Iterable[dict[str, Any]] | Mapping[int, str] | None = None,
    *,
    platform: str | None = None,
    proc_root: Path | None = None,
) -> bool:
    """True on Linux when `pid` is a `systemd --user` manager process (#2188).

    Checks `processes` first; if absent (for example when filtered out of ps),
    falls back to `/proc/<pid>/cmdline` on Linux and delegates to
    `_is_systemd_user_manager`.
    """
    current_platform = sys.platform if platform is None else platform
    if current_platform != "linux":
        return False
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return False
    if isinstance(processes, Mapping):
        if pid in processes:
            return _is_systemd_user_manager(str(processes[pid] or ""))
    elif processes is not None:
        for proc in processes:
            if proc.get("pid") == pid:
                return _is_systemd_user_manager(str(proc.get("command") or ""))
    root = Path("/proc") if proc_root is None else proc_root
    try:
        raw = (root / str(pid) / "cmdline").read_bytes()
    except OSError:
        return False
    return _is_systemd_user_manager(raw.decode("utf-8", errors="replace").replace("\0", " "))


def process_groups(
    processes: list[dict[str, Any]],
    cwd_map: dict[int, Any] | None = None,
    *,
    worktree_root: Path | None = None,
    repo: Path | None = None,
    registered: Iterable[Path] | None = None,
    pane_roots: set[int] | None = None,
    draft_roots: Iterable[Path] | None = None,
    platform: str | None = None,
    include_single: bool = False,
) -> list[ProcessGroup]:
    """Group visible processes into detached process groups (#882).

    - Only detached groups are included: every process in the group has ppid == 1,
      ppid within the group, or (on Linux only, #988) a parent that is the user's
      systemd user manager, since orphans reparent there under a systemd user service.
      No process in the group may be a herdr pane root shell.
    - Attribution directory D is determined by:
      1. Member cwd under worktree root or registered worktrees.
      2. Leader (or member) in session draft directory matching candidate worktree key.
      3. If more than one D matches, ambiguous is True.
    `platform` defaults to sys.platform and exists so tests can choose it.
    A one-process group counts only in a session draft directory, unless
    `include_single` (#2413: an orphan `vite dev` is a group of itself alone).
    """
    if not processes:
        return []
    cwd_dict = cwd_map or {}
    current_platform = sys.platform if platform is None else platform
    user_managers: set[int] = set()
    if current_platform == "linux":
        user_managers = {
            proc["pid"]
            for proc in processes
            if _is_systemd_user_manager(str(proc.get("command") or ""))
        }

    d_roots: list[Path] = []
    if draft_roots is not None:
        d_roots = [Path(r) for r in draft_roots]
    else:
        d_roots = default_draft_roots()
    d_roots_res = [_resolve(droot) for droot in d_roots]

    candidates = _candidate_worktrees(
        worktree_root=worktree_root,
        repo=repo,
        registered=registered,
        candidate_paths=cwd_dict.values(),
    )
    candidates_res = [(_resolve(cand), cand) for cand in candidates]
    wt_root_res = _resolve(worktree_root) if worktree_root is not None else None

    resolved_cwd_cache: dict[int, Path | None] = {}
    for pid, raw in cwd_dict.items():
        if isinstance(raw, tuple):
            p = raw[0]
        elif isinstance(raw, Path):
            p = raw
        elif raw:
            p = Path(raw)
        else:
            p = None
        resolved_cwd_cache[pid] = _resolve(p) if p is not None else None

    by_pgid: dict[int, list[dict[str, Any]]] = {}
    for proc in processes:
        pgid = proc.get("pgid")
        if pgid is None:
            pgid = proc["pid"]
        by_pgid.setdefault(pgid, []).append(proc)

    groups: list[ProcessGroup] = []

    for pgid, members in by_pgid.items():
        member_pids = {m["pid"] for m in members}

        # Check detached condition:
        # Every process in the group must have parent == 1 or parent in member_pids
        detached = True
        for m in members:
            ppid = m.get("ppid")
            if ppid != 1 and ppid not in member_pids and ppid not in user_managers:
                detached = False
                break
        if not detached:
            continue

        # And no process in the group is a herdr pane root shell
        if pane_roots is not None and any(m["pid"] in pane_roots for m in members):
            continue

        # A process group is either multiple processes (len(members) > 1) or has a member in a session draft directory
        has_draft = False
        for m in members:
            m_cwd_res = resolved_cwd_cache.get(m["pid"])
            if m_cwd_res is not None:
                for droot_res in d_roots_res:
                    try:
                        m_cwd_res.relative_to(droot_res)
                        has_draft = True
                        break
                    except ValueError:
                        pass
            if has_draft:
                break

        if len(members) <= 1 and not has_draft and not include_single:
            continue

        # Representative (leader)
        leader_cand = next((m for m in members if m["pid"] == pgid), None)
        if leader_cand is None:
            # Group leader has exited: pick earliest started member
            leader_cand = max(
                members,
                key=lambda p: (parse_etime_seconds(p.get("elapsed", "")), -p["pid"]),
            )
        leader = leader_cand
        leader_pid = leader["pid"]

        # Determine attribution directory D
        matched_dirs: dict[str, Path] = {}
        draft_key: str | None = None

        # 1. Member cwds under worktree_root or registered candidates
        for m in members:
            m_cwd_res = resolved_cwd_cache.get(m["pid"])
            if m_cwd_res is None:
                continue

            for cand_res, cand in candidates_res:
                try:
                    m_cwd_res.relative_to(cand_res)
                    matched_dirs[str(cand_res)] = cand
                except ValueError:
                    pass

            if wt_root_res is not None:
                try:
                    rel = m_cwd_res.relative_to(wt_root_res)
                    if rel.parts:
                        cand_path = wt_root_res / rel.parts[0]
                        matched_dirs[str(cand_path)] = cand_path
                except ValueError:
                    pass

        # 2. Check draft directory for leader (and members)
        for m in [leader, *members]:
            m_cwd_res = resolved_cwd_cache.get(m["pid"])
            if m_cwd_res is None:
                continue

            key_found: str | None = None
            for droot_res in d_roots_res:
                try:
                    rel = m_cwd_res.relative_to(droot_res)
                    if rel.parts:
                        key_found = rel.parts[0]
                        break
                except ValueError:
                    pass

            if key_found:
                draft_key = key_found
                for cand_res, cand in candidates_res:
                    if _path_matches_key(cand, key_found):
                        matched_dirs[str(cand_res)] = cand

        ambiguous = len(matched_dirs) > 1
        worktree_dir: Path | None = None
        workspace: str | None = None
        if len(matched_dirs) == 1:
            worktree_dir = next(iter(matched_dirs.values()))
            workspace = worktree_dir.name

        groups.append(
            ProcessGroup(
                pgid=pgid,
                leader_pid=leader_pid,
                leader=leader,
                members=members,
                worktree_dir=worktree_dir,
                workspace=workspace,
                ambiguous=ambiguous,
                draft_key=draft_key,
            )
        )

    return groups


# #1580: one audit or cleanup run reads each herdr pane's process info once.
# Every shell process asks for the pane shells, and each unshared read is one
# herdr call per pane. The memo lives only inside pane_roots_round(); outside a
# run every call reads, as before.
_pane_round_lock = threading.RLock()
_pane_round_memo: dict | None = None


@contextmanager
def pane_roots_round() -> Iterator[None]:
    """Share one herdr pane read across every caller until the round ends."""
    global _pane_round_memo
    with _pane_round_lock:
        outer = _pane_round_memo
        _pane_round_memo = {}
    try:
        yield
    finally:
        with _pane_round_lock:
            _pane_round_memo = outer


def pane_round_memo(key: tuple, compute: Callable[[], Any]) -> Any:
    """compute() once per key inside a round; every call reads when no round is open."""
    with _pane_round_lock:
        memo = _pane_round_memo
        if memo is None:
            return compute()
        if key not in memo:
            memo[key] = compute()
        return memo[key]


def herdr_pane_roots() -> set[int] | None:
    """The shell pids of herdr's panes, or None when herdr could not be read.

    herdr answers [] when it is down, and a live run always has at least the
    Lead's own pane, so an empty answer counts as unreadable. Inside a
    pane_roots_round() the first answer is kept for the rest of the round.
    """
    roots = pane_round_memo(("roots",), _read_herdr_pane_roots)
    return None if roots is None else set(roots)


def _read_herdr_pane_roots() -> set[int] | None:
    from cleanup import get_herdr_panes, get_pane_process_info  # local: cleanup imports this module

    panes = get_herdr_panes()
    if not panes:
        return None
    roots: set[int] = set()
    for pane in panes:
        pane_id = str(pane.get("pane_id") or "").strip()
        info = get_pane_process_info(pane_id) if pane_id else None
        if info is None:
            return None
        shell = info.get("shell_pid")
        if isinstance(shell, int) and not isinstance(shell, bool) and shell > 0:
            roots.add(shell)
    return roots


WORKER_ROOT_MISSING_EVIDENCE = "worker-root-missing"
RUNNING_EVIDENCE = "running"


def container_verdict(
    *,
    names: str,
    worktree: Path | None,
    repo: Path | None,
    coord_dir: Path | None,
    prefixes: Iterable[str],
    target: str,
    gh: Gh | None = None,
    alive: Callable[[int], bool] | None = None,
    mounts: Iterable[str] | None = None,
    worker_root: Path | None = None,
    running: bool = False,
) -> Decision:
    """May this container be removed? One rule for cleanup and audit (#825).

    ``names`` is docker's Names column; ``worktree`` is its ``ng.worktree`` label,
    or None when it has none. Checked in order, the first match decides:
    keep.json; for an unlabelled container, a mount under ``worker_root`` that is gone
    (#1581, #1758): reclaim when the container is not running, in-use when it is,
    so the rule for a gone worker mount lives here and nowhere else; no label
    (never reclaimed); a worktree path that is gone; no repository or no
    registration; no issue in the worktree's name or branch; otherwise the
    worktree's own verdict. A container shares the anonymous volume its worktree's
    database lives in, so it is removed only when the worktree is.
    """
    names = str(names or "").strip()
    wanted = [part.strip() for part in names.split(",") if part.strip()]
    kept = owner_keep_verdict(
        coord_dir,
        names=[*wanted, *([worktree.name] if worktree is not None else [])],
        paths=[worktree] if worktree is not None else (),
    )
    if kept is not None:
        return Decision(kept[0], kept[1])
    if worktree is None:
        if mounts is not None and worker_root is not None and gone_worker_mount(mounts, worker_root) is not None:
            if running:
                return Decision("in-use", RUNNING_EVIDENCE)
            return Decision("reclaim", WORKER_ROOT_MISSING_EVIDENCE)
        if DATABASE_CONTAINER_RE.search(names):
            return Decision("unsure", "database-container")
        return Decision("unsure", "unlabelled")
    if not worktree.exists():
        return Decision("reclaim", "worktree-gone")
    if repo is None:
        return Decision("unsure", "repo-not-found")
    records = worktree_records(repo)
    if records is None:
        return Decision("unsure", "registrations-unavailable")
    wanted_key = _same_key(worktree)
    record = next((item for item in records if _same_key(item["path"]) == wanted_key), None)
    if record is None:
        return Decision("unsure", "no-issue")
    issue = worktree_issue(worktree.name, record.get("branch"), prefixes)
    if issue is None:
        return Decision("unsure", "no-issue")
    # pids=[]: a container has no process of its own; the worktree's processes are
    # cleanup's to stop, and a worktree that stays keeps its container too.
    judged = worktree_verdict(
        path=worktree,
        repo=repo,
        coord_dir=coord_dir,
        prefixes=prefixes,
        target=target,
        pids=[],
        gh=gh,
        alive=alive,
    )
    if judged.verdict == "reclaim":
        return Decision("reclaim", "worktree-finished", judged.issue, "finished", judged.issue_evidence)
    if judged.verdict == "in-use":
        return Decision("in-use", judged.evidence, judged.issue, judged.issue_state, judged.issue_evidence)
    return Decision("unsure", "worktree-kept", judged.issue, judged.issue_state, judged.issue_evidence)


def gone_worker_mount(sources: Iterable[str], worker_root: Path) -> str | None:
    """The first mount source strictly under worker_root whose path no longer exists, or None (#1758).

    The rule behind audit's worker-root-missing row (#1581), used by cleanup too: a
    container with no ng.worktree label outlived the worker that started it.
    """
    root = Path(os.path.realpath(worker_root))
    for source in sources:
        if not os.path.isabs(source) or os.path.exists(source):
            continue
        resolved = Path(os.path.realpath(source))
        if resolved != root and root in resolved.parents:
            return source
    return None


def worktree_keep_names(path: Path, issue: str | None, prefixes: Iterable[str]) -> set[str]:
    """Every name --keep could name a worktree by: its name, its path, its issue (#N, N, issue-N, <prefix>-qN).

    The same names cleanup's keep_names has always used for the #856 protection.
    """
    names = {path.name, str(path), str(_resolve(path))}
    if issue is not None:
        names |= {f"#{issue}", str(issue), f"issue-{issue}"}
        names |= {f"{prefix}-q{issue}" for prefix in prefixes}
    return names


def process_verdict(
    *,
    pid: int,
    command: str,
    cwd: Path | None,
    deleted: bool,
    connections: int | None,
    repo: Path | None,
    worktree_root: Path | None,
    coord_dir: Path | None,
    prefixes: Iterable[str],
    target: str,
    keep_set: Iterable[str] = (),
    pane_roots: set[int] | None,
    gh: Gh | None = None,
    alive: Callable[[int], bool] | None = None,
    registered: Iterable[Path] | None = None,
    started_at: datetime | None = None,
    group_workspace: str | None = None,
    group_commands: Iterable[str] | None = None,
    ambiguous_group: bool = False,
    group_pids: Iterable[int] | None = None,
) -> Decision:
    """May this process be stopped? One rule for cleanup and audit (#825, #882).

    ``cwd`` is the working directory, or None when unreadable; ``deleted`` says
    lsof marked it ``(deleted)``; ``connections`` counts established connections
    on its listening ports, or None when unreadable; ``pane_roots`` holds herdr
    pane shell pids, or None when herdr is unreadable. ``registered`` overrides
    the registrations read from ``repo``. The first matching rule decides.
    """
    prefixes = set(prefixes)
    keep = {str(item) for item in keep_set}
    keep |= {str(_resolve(Path(item).expanduser())) for item in keep if "/" in item}
    cwd_path = _resolve(Path(cwd)) if cwd is not None else None
    root = _resolve(Path(worktree_root)) if worktree_root is not None else None

    # Group attribution takes priority over process cwd (#882)
    workspace: str | None = group_workspace
    if workspace is None and cwd_path is not None and root is not None:
        try:
            relative = cwd_path.relative_to(root)
        except ValueError:
            relative = None
        if relative is not None and relative.parts:
            workspace = relative.parts[0]
    workspace_issue = issue_of_name(workspace, prefixes, ("worker", "relay")) if workspace else None

    # 1: --keep, and keep.json (#859). --keep names the process, its worktree, or its issue.
    keep_names = {str(pid)}
    if group_pids is not None:
        keep_names |= {str(p) for p in group_pids}
    if workspace is not None and root is not None:
        keep_names |= worktree_keep_names(root / workspace, workspace_issue, prefixes)
    if keep & keep_names:
        return Decision("in-use", "keep", workspace_issue)
    kept = owner_keep_verdict(
        coord_dir,
        names=[workspace, *keep_names] if workspace is not None else list(keep_names),
        paths=[cwd_path] if cwd_path is not None else [],
    )
    if kept is not None:
        return Decision(kept[0], kept[1], workspace_issue)

    # 2
    if cwd_path is None and not group_workspace:
        return Decision("unsure", "cwd-not-readable")

    # 3: a pane's own shell is never reclaimed; without herdr, a shell is unknown
    if pane_roots is not None and pid in pane_roots:
        return Decision("in-use", "pane-root")
    if pane_roots is None and is_pane_shell(command):
        return Decision("unsure", "herdr-unavailable")

    # Ambiguous group: hits multiple worktrees (#882)
    if ambiguous_group:
        return Decision("unsure", "ambiguous-group")

    # 4: outside every worktree root
    if workspace is None:
        if deleted:
            return Decision("unsure", "cwd-deleted")
        return Decision("in-use", "outside-root")

    # 5: shared infrastructure is never stopped (#590)
    # Evaluated on the whole group: any non-worker command keeps the group (#882)
    cmds_to_check = [command]
    if group_commands is not None:
        cmds_to_check = list(group_commands)
    if any(not is_worker_process(c) for c in cmds_to_check):
        return Decision("in-use", "shared-infra")

    # 6, 7: a connected process is someone's in-use server
    if connections is None:
        return Decision("unsure", "connections-unavailable")
    if connections > 0:
        return Decision("in-use", "connected", workspace_issue)

    # Lead finished check (#881, #882 revision 1):
    # A resource declared finished by --finish has its processes reclaimed directly
    # after keep/connections checks, without checking worktree deletion protections.
    start_time = started_at if started_at is not None else pid_started_at(pid)
    finished = lead_finished(coord_dir, workspace, start_time)
    if finished is True:
        return Decision("reclaim", "lead-finished")

    # 8: the workspace's own directory is missing or not a registered worktree
    records = worktree_records(repo) if repo is not None else None
    if registered is None:
        if records is None:
            return Decision("unsure", "registrations-unavailable")
        registered_keys = {_same_key(item["path"]) for item in records}
    else:
        registered_keys = {_same_key(item) for item in registered}
    worktree_dir = (root / workspace) if root is not None else None
    worktree_key = _same_key(worktree_dir) if worktree_dir is not None else ""
    if worktree_dir is None or not worktree_dir.exists() or worktree_key not in registered_keys:
        return Decision("reclaim", "orphan")

    # 9: a registered worktree whose name and branch name no issue
    record = next((item for item in (records or []) if _same_key(item["path"]) == worktree_key), None)
    issue = worktree_issue(workspace, record.get("branch") if record else None, prefixes)
    if issue is None:
        if finished is None:
            return Decision("unsure", "finished-unreadable")
        return Decision("unsure", "issue-not-in-cwd")
    if repo is None:
        return Decision("unsure", "repo-not-readable", issue)
    if records is None:
        return Decision("unsure", "registrations-unavailable", issue)

    # 10: the issue decides, and every worktree it has holds it back (#856)
    judged = judge(issue=issue, repo=repo, coord_dir=coord_dir, gh=gh, alive=alive)
    if judged.finished is None:
        return Decision("unsure", judged.evidence, issue, None, judged.evidence)
    if judged.finished is False:
        return Decision("unsure", "not-finished", issue, "not-finished", judged.evidence)
    open_prs = branch_prs(issue, repo, gh)
    if open_prs is not None and any(item.get("state") == "OPEN" for item in open_prs):
        return Decision("unsure", "open-pr", issue)
    siblings = [item["path"] for item in records[1:] if worktree_issue(item["path"].name, item.get("branch"), prefixes) == issue]
    if worktree_key not in {_same_key(item) for item in siblings}:
        siblings.append(worktree_dir)
    for sibling in siblings:
        if keep & worktree_keep_names(sibling, issue, prefixes):
            return Decision("in-use", "keep", issue)
        held = worktree_verdict(
            path=sibling,
            repo=repo,
            coord_dir=coord_dir,
            prefixes=prefixes,
            target=target,
            pids=[],
            gh=gh,
            alive=alive,
        )
        if held.verdict != "reclaim":
            return Decision("unsure", held.evidence, issue, None, judged.evidence)
    return Decision("reclaim", "finished", issue, "finished", judged.evidence)


# #2413: a worktree that stays registered but nobody uses. A dead worker's test
# database keeps running and the vite dev a killed vitest started keeps its
# memory; the reclaim rules above keep both while the worktree is registered.
# These two verdicts may answer "stop": docker stop (volume kept) or stopping
# the detached group. Removal stays with container_verdict's "reclaim".
IDLE_MINUTES_DEFAULT = 15
STOP_EVIDENCE = "idle"
# Postgres client connections other than the one asking (#2413).
POSTGRES_CLIENTS_SQL = (
    "select count(*) from pg_stat_activity where backend_type='client backend' and pid<>pg_backend_pid()"
)


def _detached_pids(processes: Iterable[dict[str, Any]], pane_roots: set[int], platform: str | None) -> set[int]:
    """Pids whose whole process group is detached, by process_groups' rule (#882, #988)."""
    procs = list(processes)
    user_managers: set[int] = set()
    if (sys.platform if platform is None else platform) == "linux":
        user_managers = {p["pid"] for p in procs if _is_systemd_user_manager(str(p.get("command") or ""))}
    by_pgid: dict[int, list[dict[str, Any]]] = {}
    for proc in procs:
        pgid = proc.get("pgid")
        by_pgid.setdefault(proc["pid"] if pgid is None else pgid, []).append(proc)
    detached: set[int] = set()
    for members in by_pgid.values():
        pids = {m["pid"] for m in members}
        if pids & pane_roots:
            continue
        if all(m.get("ppid") == 1 or m.get("ppid") in pids or m.get("ppid") in user_managers for m in members):
            detached |= pids
    return detached


def worktree_in_use(
    worktree: Path,
    *,
    processes: Iterable[dict[str, Any]],
    cwd_map: Mapping[int, Any],
    pane_roots: set[int],
    platform: str | None = None,
) -> bool:
    """Whether a live agent or test process works in this worktree (#2413).

    A process counts when its working directory is the worktree or under it and
    it is a Herdr pane shell or belongs to a process group that has not
    detached. A dead worker leaves only detached groups behind.
    """
    procs = list(processes)
    wanted = _resolve(Path(worktree))
    detached = _detached_pids(procs, pane_roots, platform)
    for proc in procs:
        pid = proc["pid"]
        raw = cwd_map.get(pid)
        if raw is None:
            continue
        cwd = _resolve(Path(raw[0] if isinstance(raw, tuple) else raw))
        if cwd != wanted and wanted not in cwd.parents:
            continue
        if pid in pane_roots or pid not in detached:
            return True
    return False


def _under_root(path: Path, worktree_root: Path) -> bool:
    resolved, root = _resolve(Path(path)), _resolve(Path(worktree_root))
    return resolved != root and root in resolved.parents


def _idle_facts_unreadable(
    registered: Iterable[Path] | None,
    processes: Iterable[dict[str, Any]] | None,
    cwd_map: Mapping[int, Any] | None,
    pane_roots: set[int] | None,
) -> str | None:
    """The first fact that could not be read, as evidence; None when all were (#2413)."""
    if registered is None:
        return "registrations-unavailable"
    if processes is None:
        return "processes-unavailable"
    if cwd_map is None:
        return "cwd-unavailable"
    # A live Lead has its own pane, so an empty answer means Herdr could not be read.
    if not pane_roots:
        return "herdr-unavailable"
    return None


def idle_container_verdict(
    *,
    names: str,
    worktree: Path | None,
    worktree_root: Path,
    coord_dir: Path | None,
    keep_set: Iterable[str] = (),
    registered: Iterable[Path] | None,
    processes: Iterable[dict[str, Any]] | None,
    cwd_map: Mapping[int, Any] | None,
    pane_roots: set[int] | None,
    started_at: datetime | None,
    connections: int | None,
    now: datetime | None = None,
    idle_minutes: float = IDLE_MINUTES_DEFAULT,
    platform: str | None = None,
    auto_remove: bool | None = False,
) -> Decision:
    """May this running ng.worktree container be stopped with docker stop? (#2413)

    Only a container whose worktree is registered, lies under this cleanup's
    Worktree root (real paths, #994), has no live agent or test process, was
    started ``idle_minutes`` ago or earlier and has no Postgres client
    connection answers "stop". Anything that could not be read answers unsure.
    ``auto_remove`` is ``HostConfig.AutoRemove`` (``docker run --rm``): docker
    stop would delete such a container with its anonymous volumes, so True
    keeps it and None (unreadable) answers unsure.
    """
    wanted = [part.strip() for part in str(names or "").split(",") if part.strip()]
    keep = {str(item) for item in keep_set}
    keep_names = set(wanted)
    if worktree is not None:
        keep_names |= worktree_keep_names(Path(worktree), None, ())
    if keep & keep_names:
        return Decision("in-use", "keep")
    kept = owner_keep_verdict(
        coord_dir,
        names=[*wanted, *([Path(worktree).name] if worktree is not None else [])],
        paths=[Path(worktree)] if worktree is not None else (),
    )
    if kept is not None:
        return Decision(kept[0], kept[1])
    if worktree is None:
        return Decision("in-use", "unlabelled")
    if not _under_root(Path(worktree), worktree_root):
        return Decision("in-use", "outside-root")
    if auto_remove is None:
        return Decision("unsure", "auto-remove-unavailable")
    if auto_remove:
        return Decision("in-use", "auto-remove")
    unreadable = _idle_facts_unreadable(registered, processes, cwd_map, pane_roots)
    if unreadable is not None:
        return Decision("unsure", unreadable)
    if _same_key(Path(worktree)) not in {_same_key(Path(item)) for item in registered or ()}:
        return Decision("unsure", "not-registered")
    if worktree_in_use(Path(worktree), processes=processes or (), cwd_map=cwd_map or {},
                       pane_roots=pane_roots or set(), platform=platform):
        return Decision("in-use", "worktree-in-use")
    if started_at is None:
        return Decision("unsure", "started-unavailable")
    moment = now if now is not None else datetime.now(timezone.utc)
    if moment - started_at < timedelta(minutes=idle_minutes):
        return Decision("in-use", "recently-started")
    if connections is None:
        return Decision("unsure", "connections-unavailable")
    if connections > 0:
        return Decision("in-use", "connected")
    return Decision("stop", STOP_EVIDENCE)


def idle_group_verdict(
    *,
    group: ProcessGroup,
    worktree_root: Path,
    coord_dir: Path | None,
    keep_set: Iterable[str] = (),
    registered: Iterable[Path] | None,
    processes: Iterable[dict[str, Any]] | None,
    cwd_map: Mapping[int, Any] | None,
    pane_roots: set[int] | None,
    connections: int | None,
    platform: str | None = None,
) -> Decision:
    """May this detached process group (a killed vitest's vite dev) be stopped? (#2413)

    The group must be attributed to one registered worktree under this
    cleanup's Worktree root, consist of worker processes only, have no external
    connection, and its worktree must have no live agent or test process.
    Anything that could not be read answers unsure.
    """
    pids = [m["pid"] for m in group.members]
    worktree = group.worktree_dir
    keep = {str(item) for item in keep_set}
    keep_names = {str(pid) for pid in pids}
    if worktree is not None:
        keep_names |= worktree_keep_names(Path(worktree), None, ())
    if keep & keep_names:
        return Decision("in-use", "keep")
    kept = owner_keep_verdict(
        coord_dir,
        names=[*keep_names, *([Path(worktree).name] if worktree is not None else [])],
        paths=[Path(worktree)] if worktree is not None else (),
    )
    if kept is not None:
        return Decision(kept[0], kept[1])
    if group.ambiguous:
        return Decision("unsure", "ambiguous-group")
    if worktree is None:
        return Decision("unsure", "no-worktree")
    if not _under_root(Path(worktree), worktree_root):
        return Decision("in-use", "outside-root")
    unreadable = _idle_facts_unreadable(registered, processes, cwd_map, pane_roots)
    if unreadable is not None:
        return Decision("unsure", unreadable)
    if _same_key(Path(worktree)) not in {_same_key(Path(item)) for item in registered or ()}:
        return Decision("unsure", "not-registered")
    if any(not is_worker_process(str(m.get("command") or "")) for m in group.members):
        return Decision("in-use", "shared-infra")
    if worktree_in_use(Path(worktree), processes=processes or (), cwd_map=cwd_map or {},
                       pane_roots=pane_roots or set(), platform=platform):
        return Decision("in-use", "worktree-in-use")
    if connections is None:
        return Decision("unsure", "connections-unavailable")
    if connections > 0:
        return Decision("in-use", "connected")
    return Decision("stop", STOP_EVIDENCE)


def directory_verdict(
    path: Path,
    repo: Path,
    coord_dir: Path | None,
    prefixes: Iterable[str],
    pids: list[int] | None = None,
    keep_set: set[str] | None = None,
    gh: Gh | None = None,
) -> Decision:
    """Judge an unregistered directory under worktree root (#883, #2450).

    Rules 0-7:
    0: keep.json or keep_set -> in-use owner-keep
    1: symlink or not a directory -> unsure not-a-directory
    2: prefix not in registered prefixes -> unsure unregistered-prefix
    3: has .git file or directory -> unsure has-git, except a dangling .git (#2450): a regular
       file holding one line ``gitdir: <p>`` whose <p> is a directory under ``<repo>/.git/worktrees/``
       that no longer exists (a ``git worktree remove`` that stopped half way). Such a directory is
       judged on, and its .git file is left out of the content check.
    3a (#2450): a name carrying an issue (worker or relay kind) asks the shared ``judge`` first,
       with ``gh`` injected as ``issue_verdict`` takes it: unknown -> unsure <evidence>;
       not finished -> in-use not-finished; finished -> judged on. Other names skip this.
    4: process table unavailable (pids is None) -> unsure process-unavailable;
       has process -> in-use process pids=...
    5: modified within 2 hours -> unsure recent
    6: content check:
       - Pure cache dirs unconditionally skipped
       - Rebuildable ignored dirs/files skipped only if git check-ignore confirms
       - Paths the main checkout's ``.lead-rebuildable`` declares are skipped (#2450, the same
         declaration ``worktree_verdict`` rule 6 reads, #1578)
       - Ordinary files computed via git hash-object and verified in git rev-list --objects --all
       - Symlinks outside rebuildable dirs -> unsure unsaved-files
       - Command failure or timeout -> unsure content-unavailable
    7: all content in reachable commits -> reclaim in-git
    """
    path = Path(path)
    # Rule 0
    if keep_set is not None:
        if path.name in keep_set or str(path) in keep_set:
            return Decision("in-use", OWNER_KEEP_EVIDENCE)
    kept = owner_keep_verdict(coord_dir, names=(path.name,), paths=(path,))
    if kept is not None:
        return Decision(kept[0], kept[1])

    # Rule 1
    if path.is_symlink() or not path.is_dir():
        return Decision("unsure", "not-a-directory")

    # Rule 2
    allowed = set(prefixes)
    if not any(path.name.startswith(f"{p}-") for p in allowed):
        return Decision("unsure", "unregistered-prefix")

    # Rule 3
    git_entry = path / ".git"
    dangling_git = _dangling_git_file(path, repo)
    if (git_entry.exists() or git_entry.is_symlink()) and not dangling_git:
        return Decision("unsure", "has-git")

    # Rule 3a: an issue's directory goes only once the issue is finished.
    parsed = parse_name(path.name, allowed)
    if parsed is not None and parsed.kind in ("worker", "relay"):
        finished = judge(issue=parsed.number, repo=repo, coord_dir=coord_dir or repo, gh=gh)
        if finished.finished is None:
            return Decision("unsure", finished.evidence)
        if finished.finished is False:
            return Decision("in-use", "not-finished")

    # Rule 4
    if pids is None:
        return Decision("unsure", "process-unavailable")
    if pids:
        pid_text = ",".join(str(p) for p in sorted(pids))
        return Decision("in-use", f"process pids={pid_text}")

    # Rule 5
    try:
        idle_since = newest_worktree_mtime(path)
    except OSError:
        return Decision("unsure", "status-unavailable")
    if time.time() - idle_since < TEMP_WORKTREE_IDLE_SECONDS:
        return Decision("unsure", "recent")

    # Rule 6
    declared = read_declaration(repo)[0]
    files_to_check: list[Path] = []
    for root, dirs, files in os.walk(path):
        root_path = Path(root)
        try:
            rel_root = root_path.relative_to(path)
        except ValueError:
            return Decision("unsure", "content-unavailable")

        dirs_to_skip: list[str] = []
        for d in dirs:
            dir_full = root_path / d
            if d == ".git" or (dir_full / ".git").exists():
                return Decision("unsure", "has-git")
            if d in PURE_CACHE_NAMES:
                dirs_to_skip.append(d)
                continue
            if declared and _declared((rel_root / d).as_posix(), declared):
                dirs_to_skip.append(d)
                continue
            if any(fnmatch.fnmatchcase(d, pat) for pat in REBUILDABLE_IGNORED_NAMES):
                rel_d = (rel_root / d).as_posix()
                try:
                    proc_ci = subprocess.run(
                        ["git", "-C", str(repo), "check-ignore", "--no-index", "--stdin"],
                        input=f"{rel_d}/\n{rel_d}\n",
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                except (subprocess.SubprocessError, OSError):
                    return Decision("unsure", "content-unavailable")
                if proc_ci.returncode > 1:
                    return Decision("unsure", "content-unavailable")
                if proc_ci.stdout.strip():
                    dirs_to_skip.append(d)
                    continue

            if dir_full.is_symlink():
                return Decision("unsure", "unsaved-files")

        for d in dirs_to_skip:
            dirs.remove(d)

        for f in files:
            file_full = root_path / f
            if f == ".git":
                if dangling_git and root_path == path:
                    continue
                return Decision("unsure", "has-git")
            if file_full.is_symlink():
                return Decision("unsure", "unsaved-files")
            if f in PURE_CACHE_NAMES:
                continue
            if declared and _declared((rel_root / f).as_posix(), declared):
                continue
            if any(fnmatch.fnmatchcase(f, pat) for pat in REBUILDABLE_IGNORED_NAMES):
                rel_f = (rel_root / f).as_posix()
                try:
                    proc_ci = subprocess.run(
                        ["git", "-C", str(repo), "check-ignore", "--no-index", "--stdin"],
                        input=f"{rel_f}\n",
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                except (subprocess.SubprocessError, OSError):
                    return Decision("unsure", "content-unavailable")
                if proc_ci.returncode > 1:
                    return Decision("unsure", "content-unavailable")
                if proc_ci.stdout.strip():
                    continue

            files_to_check.append(file_full)

    if files_to_check:
        timeout = max(60, int(30 * (len(files_to_check) / 1000 + 1)))
        try:
            stdin_input = "\n".join(str(p.resolve()) for p in files_to_check) + "\n"
            proc_hash = subprocess.run(
                ["git", "-C", str(repo), "hash-object", "--no-filters", "--stdin-paths"],
                input=stdin_input,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except (subprocess.SubprocessError, OSError):
            return Decision("unsure", "content-unavailable")
        if proc_hash.returncode != 0:
            return Decision("unsure", "content-unavailable")

        blob_shas = [line.strip() for line in proc_hash.stdout.splitlines() if line.strip()]
        if len(blob_shas) != len(files_to_check):
            return Decision("unsure", "content-unavailable")

        try:
            proc_rev = subprocess.run(
                ["git", "-C", str(repo), "rev-list", "--objects", "--all"],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
        except (subprocess.SubprocessError, OSError):
            return Decision("unsure", "content-unavailable")
        if proc_rev.returncode != 0:
            return Decision("unsure", "content-unavailable")

        reachable_shas = {
            line.split(maxsplit=1)[0]
            for line in proc_rev.stdout.splitlines()
            if line.strip()
        }

        for sha in blob_shas:
            if sha not in reachable_shas:
                return Decision("unsure", "unsaved-files")

    # Rule 7
    return Decision("reclaim", "in-git")


def _dangling_git_file(path: Path, repo: Path) -> bool:
    """Is ``path/.git`` the leftover of a worktree whose registration is gone (#2450)?

    True only for a regular file (not a link, not a directory) of exactly one line
    ``gitdir: <p>`` where <p>, resolved against ``path``, names a directory directly under
    ``<repo>/.git/worktrees/`` that does not exist. Anything else, or anything unreadable, is False.
    """
    git_entry = path / ".git"
    try:
        if git_entry.is_symlink() or not git_entry.is_file():
            return False
        text = git_entry.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    lines = [line for line in text.splitlines() if line.strip()]
    if len(lines) != 1 or not lines[0].startswith("gitdir: "):
        return False
    raw = lines[0][len("gitdir: "):].strip()
    if not raw:
        return False
    target = Path(raw)
    if not target.is_absolute():
        target = path / target
    try:
        worktrees = (Path(repo) / ".git" / "worktrees").resolve()
        resolved = Path(os.path.normpath(target))
        if resolved.parent != worktrees:
            resolved = target.resolve()
    except (OSError, RuntimeError):
        return False
    if resolved.parent != worktrees:
        return False
    return not (resolved.exists() or resolved.is_symlink())
