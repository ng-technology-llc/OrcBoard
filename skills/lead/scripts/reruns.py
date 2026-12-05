#!/usr/bin/env python3
"""How many times has this commit been rerun, and may it be rerun again? (#1516)

One budget per commit is shared by relay's automatic rerun and the lead's
manual `gh run rerun`: RERUN_LIMIT reruns in total, counted per commit (a new
commit starts from 0), not per run and not per kind. Before this module the
count lived only in relay's own state (`ci_rerun_heads`), so a rerun the lead
ran by hand used no budget and left no trace.

A rerun is seen from two sources, and one seen in either source uses the budget:

  1. `ci-reruns.json` in the coordination directory. One record per rerun:
     `kind` (`auto` or `manual`), `attempt` (the attempt that rerun opened;
     the first run is attempt 1, so the first rerun is 2), `files` (the files
     that failed, a list), `issue`, `pr`, `head`, `run`, `at`. An old record
     (one per file, with `file` and no `kind`) is read as an `auto` rerun.
  2. GitHub: the `run_attempt` of each run of the commit. A run on attempt N
     was rerun N-1 times, also when nobody wrote a record.

An attempt counts only when it really ran. An attempt whose run was cancelled
(the attempt's `conclusion` is `cancelled`) is looked at through its cancelled
jobs only: when not one cancelled job started, the attempt used no CI time and
is not counted. A job did not start when its `started_at` is empty, or when it
has no steps (a job cancelled while still queued carries the time it was queued
but never ran a step). Other jobs of that attempt say nothing about it: this
project's `always()` summary jobs (`drive`, `dev-red`) run and take steps even
when every real job was cancelled, and `gh run rerun --failed` lists the jobs
that passed before, with their old start times, in the new attempt. An attempt
that was not cancelled (it ended `failure` or `success`) is counted, also when
some of its jobs were cancelled by a failure next to them. When the attempt or
its jobs cannot be read, it is counted: an unproven rerun must not be repeated.
The same check applies to an attempt a record names: a record written before
`gh run rerun` does not use the budget when that attempt was then cancelled
before anything started.

An attempt after the first counts only when an earlier attempt of the same run
really ran (#2138). When every earlier attempt was cancelled before anything
started (CI was yielded to another pull request), the attempt is a restore: it
gives back the check that was yielded and reruns no failure, so it uses no
budget. Attempt 1 ran, 2 was yielded, 3 ran: 3 reruns 1's failure and counts.
`rerun.py` marks the record of a restore `"restore": true` with no files; a
marked record is not counted and stays out of append_records' repeat check.

A rerun whose attempt ran into a CI incident uses no budget (#1521): a failed
job of that attempt ran (`started_at` to `completed_at`) while an incident of
a scope it ran under (`app`, `pool:<label>`, `host:<machine>`, matched as in
#1520) was on, by this machine's incident history (cisignal.in_incident). At
most one rerun per commit is exempt, and only while the incident signal can be
read: no evidence, no exemption. The record of the rerun opened after such an
attempt carries `"incident": "<scope>"`; marked records stay out of
append_records' repeat check, so a failure an incident caused never makes the
same file a second failure.

Command line (read only; it never reruns, cancels or writes ci-reruns.json;
reading the incident signal updates cisignal's history):

    reruns.py check --head <sha> [--coord-dir DIR]

Exit 0 and no `rerun-limit` in stdout: the commit may be rerun. Exit 1 and
`rerun-limit` in stdout: the limit is used up. Exit 2: the answer could not be
read (the reason is on stderr). The coordination directory defaults to the one
the lead finds from the current directory, as `keep.py` does.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import _product  # noqa: E402
from orc.base import github  # noqa: E402

import cisignal  # noqa: E402
from coordfile import default_coord_dir  # noqa: E402

RERUN_LIMIT = 1
CI_RERUNS_FILE = "ci-reruns.json"
CI_RERUNS_LOCK = "ci-reruns.lock"
RUN_LIST_LIMIT = "100"

# The mark on a rerun record whose rerun was opened after an attempt that ran
# into a CI incident: `"incident": "<scope>"` (#1521).
INCIDENT_KEY = "incident"
# The mark on the record of a restore: a rerun of a run none of whose attempts
# had run yet (CI was yielded before it started), `"restore": true` (#2138).
RESTORE_KEY = "restore"

RunCmd = Callable[[list[str]], "subprocess.CompletedProcess[str]"]
RunGh = Callable[[list[str]], Any]
# A rerun is the (run id, attempt) it opened; attempt is None for an old record.
Rerun = tuple[int, "int | None"]


class RerunsError(Exception):
    """The count could not be read (gh failed, or the record file is unreadable)."""


def _default_run_cmd(cmd: list[str]) -> "subprocess.CompletedProcess[str]":
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(cmd, 1, "", str(exc))


def _default_run_gh(args: list[str]) -> github.Result | subprocess.CompletedProcess[str]:
    try:
        return github.call(args, timeout=120)
    except github.GitHubError as exc:
        return subprocess.CompletedProcess(list(args), 1, "", str(exc))


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


# --- ci-reruns.json ---------------------------------------------------------


def record_files(record: Any) -> list[str] | None:
    """The failed files of a record: `files` (new) or the single `file` (old).

    None when the record is not readable in either shape.
    """
    if not isinstance(record, dict):
        return None
    files = record.get("files")
    if isinstance(files, list):
        if all(isinstance(name, str) and name for name in files):
            return list(files)
        return None
    name = record.get("file")
    if isinstance(name, str) and name:
        return [name]
    return None


def read_records(path: Path) -> list[dict[str, Any]]:
    """The records of ci-reruns.json; [] when the file does not exist.

    Raises RerunsError when the file or one record is not readable.
    """
    if not path.is_file():
        return []
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RerunsError(f"{path.name} unreadable: {exc}") from exc
    if not isinstance(parsed, list):
        raise RerunsError(f"{path.name} unreadable: not a list")
    for record in parsed:
        if record_files(record) is None:
            raise RerunsError(f"{path.name} unreadable: a record has no file")
    return parsed


def append_records(
    coord_dir: Path,
    files: list[str],
    entries: list[dict[str, Any]],
) -> tuple[str, str]:
    """Append entries unless one of files is already recorded.

    Files of records marked `incident` (#1521) or `restore` (#2138) are not
    taken as recorded; the caller passes no files for a rerun after an
    incident, as rerun.py does.

    Returns ("appended", ""), ("repeat", path), or ("unreadable", ""). The read
    and the write share one exclusive file lock.
    """
    path = coord_dir / CI_RERUNS_FILE
    lock_path = coord_dir / CI_RERUNS_LOCK
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            records = read_records(path)
        except RerunsError:
            return ("unreadable", "")
        known: set[str] = set()
        for record in records:
            # A failure an incident caused says nothing about the file (#1521),
            # nor does a restore of a yielded check (#2138).
            if record.get(INCIDENT_KEY) or record.get(RESTORE_KEY):
                continue
            known.update(record_files(record) or [])
        for rel_path in files:
            if rel_path in known:
                return ("repeat", rel_path)
        records.extend(entries)
        payload = json.dumps(records, indent=2) + "\n"
        temporary = coord_dir / f"{CI_RERUNS_FILE}.tmp"
        write_fd = os.open(temporary, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
        try:
            os.write(write_fd, payload.encode("utf-8"))
        finally:
            os.close(write_fd)
        os.replace(temporary, path)
        os.chmod(path, 0o600)
        return ("appended", "")
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def reruns_in_records(records: list[dict[str, Any]], head: str) -> set[Rerun]:
    """The reruns of this commit that the records show, manual and auto alike.

    A record marked `restore` is not a rerun (#2138).
    """
    seen: set[Rerun] = set()
    for record in records:
        if record.get("head") != head or record.get(RESTORE_KEY):
            continue
        run = _as_int(record.get("run"))
        # A record whose run is missing still counts as one rerun (run -1).
        seen.add((run if run is not None else -1, _as_int(record.get("attempt"))))
    return seen


# --- GitHub -----------------------------------------------------------------


def attempt_started(jobs: list[Any]) -> bool:
    """True when at least one of these cancelled jobs really started.

    The jobs API of GitHub lists a cancelled-before-start job with a null
    `started_at` (and a step still pending), or, when it was cancelled while
    queued, with a `started_at` equal to its queue time and no steps. Neither
    ran anything. A cancelled job that has a start time and at least one step
    ran for a while before it was cancelled. Pass only the cancelled jobs of
    the attempt (see attempt_ran).
    """
    for job in jobs:
        if not isinstance(job, dict):
            continue
        steps = job.get("steps")
        if job.get("started_at") and isinstance(steps, list) and steps:
            return True
    return False


def finished_before_yield(jobs: list[Any]) -> bool:
    """True when a job of this cancelled attempt ran to its end before the rest was cancelled.

    When CI is yielded, a job that had already finished keeps its result
    (failure or success) and the jobs still queued are cancelled. The
    `always()` summary jobs (`drive`, `dev-red`) run only after that
    cancellation, so they start after it and do not count. The cancellation
    time is the earliest `completed_at` of the cancelled jobs; a job counts
    when it has steps and its own `completed_at` is earlier. Without those
    times nothing counts (#2138 review: run 45389027270, attempt 1).
    """
    cancelled_at = [
        job.get("completed_at")
        for job in jobs
        if isinstance(job, dict) and job.get("conclusion") == "cancelled" and isinstance(job.get("completed_at"), str)
    ]
    if not cancelled_at:
        return False
    yielded_at = min(cancelled_at)
    for job in jobs:
        if not isinstance(job, dict) or job.get("conclusion") in ("cancelled", "skipped", None):
            continue
        steps = job.get("steps")
        completed = job.get("completed_at")
        if job.get("started_at") and isinstance(steps, list) and steps and isinstance(completed, str):
            if completed < yielded_at:
                return True
    return False


def attempt_ran(run_gh: RunGh, run_id: int, attempt: int) -> bool:
    """False only when GitHub proves the attempt was cancelled before anything started.

    Anything else is True: an attempt that was not cancelled, one with a
    cancelled job that started, one with no cancelled job to judge by, and one
    GitHub cannot be read for.
    """
    return _attempt_ran(run_gh, run_id, attempt, finished_counts=False)


def earlier_attempt_ran(run_gh: RunGh, run_id: int, attempt: int) -> bool:
    """attempt_ran, and also True when a job finished before CI was yielded (#2138).

    Used for the attempts before the one being judged: an attempt whose real
    job already finished red before the rest was cancelled ran, so the next
    attempt reruns that failure and is not a restore. Whether the attempt
    being judged ran stays attempt_ran.
    """
    return _attempt_ran(run_gh, run_id, attempt, finished_counts=True)


def _attempt_ran(run_gh: RunGh, run_id: int, attempt: int, *, finished_counts: bool) -> bool:
    res = run_gh(["api", f"repos/{{owner}}/{{repo}}/actions/runs/{run_id}/attempts/{attempt}"])
    if res.returncode != 0:
        return True
    try:
        parsed = json.loads(res.stdout)
    except json.JSONDecodeError:
        return True
    if not isinstance(parsed, dict) or parsed.get("conclusion") != "cancelled":
        return True
    jobs = _attempt_jobs(run_gh, run_id, attempt)
    if jobs is None:
        return True
    cancelled = [job for job in jobs if isinstance(job, dict) and job.get("conclusion") == "cancelled"]
    if not cancelled:
        return True
    if attempt_started(cancelled):
        return True
    return finished_counts and finished_before_yield(jobs)


def _attempt_jobs(run_gh: RunGh, run_id: int, attempt: int) -> list[Any] | None:
    """The jobs of one attempt, or None when GitHub cannot be read."""
    res = run_gh(
        [
            "api",
            f"repos/{{owner}}/{{repo}}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100",
        ]
    )
    if res.returncode != 0:
        return None
    try:
        parsed = json.loads(res.stdout)
    except json.JSONDecodeError:
        return None
    jobs = parsed.get("jobs") if isinstance(parsed, dict) else None
    return jobs if isinstance(jobs, list) else None


def attempt_job_runners(run_gh: RunGh, run_id: int, attempt: int) -> list[dict[str, Any]] | None:
    """Each job of one attempt as `{conclusion, labels, runner_name}`; None when unreadable.

    The same jobs endpoint attempt_ran reads; `gh run view --json jobs` has no
    labels or runner names. cisignal.py matches failed jobs to incident lights
    with these (#1520).
    """
    jobs = _attempt_jobs(run_gh, run_id, attempt)
    if jobs is None:
        return None
    return [
        {
            "conclusion": job.get("conclusion"),
            "labels": job.get("labels") if isinstance(job.get("labels"), list) else [],
            "runner_name": job.get("runner_name"),
        }
        for job in jobs
        if isinstance(job, dict)
    ]


def ran_before(ran: Callable[[int, int], bool], run_id: int, attempt: int) -> bool:
    """True when an attempt of run_id before `attempt` really ran (#2138).

    `ran(run, attempt)` is earlier_attempt_ran or a cached form of it. Looks
    from attempt 1 on and stops at the first that ran. False means every
    earlier attempt was cancelled before anything in it ran or finished:
    `attempt` is a restore.
    """
    return any(ran(run_id, earlier) for earlier in range(1, attempt))


def list_runs(head: str, run_gh: RunGh) -> list[dict[str, Any]]:
    """Every run of the commit, with the latest `attempt` of each."""
    res = run_gh(
        [
            "run",
            "list",
            "--commit",
            head,
            "--limit",
            RUN_LIST_LIMIT,
            "--json",
            "databaseId,conclusion,name,attempt",
        ]
    )
    if res.returncode != 0:
        raise RerunsError("run list failed")
    try:
        runs = json.loads(res.stdout)
    except json.JSONDecodeError as exc:
        raise RerunsError("run list unreadable") from exc
    if not isinstance(runs, list) or not all(isinstance(run, dict) for run in runs):
        raise RerunsError("run list unreadable")
    return runs


def run_attempt_of(run: dict[str, Any]) -> int:
    """The latest attempt of a run row; 1 when the row does not say."""
    value = _as_int(run.get("attempt", run.get("run_attempt")))
    return value if value is not None and value >= 1 else 1


def attempts_on_github(runs: list[dict[str, Any]]) -> set[Rerun]:
    """The reruns GitHub shows before any check: each attempt after the first."""
    seen: set[Rerun] = set()
    for run in runs:
        run_id = _as_int(run.get("databaseId"))
        if run_id is None:
            continue
        for attempt in range(2, run_attempt_of(run) + 1):
            seen.add((run_id, attempt))
    return seen


def _job_scopes(job: dict[str, Any], hosts: dict[str, list[str]]) -> list[str]:
    """The incident scopes a job ran under: `app`, `pool:<label>`, `host:<machine>` (#1520)."""
    scopes = ["app"]
    labels = job.get("labels")
    for label in labels if isinstance(labels, list) else []:
        if isinstance(label, str) and cisignal.NAME.fullmatch(label):
            scopes.append(f"pool:{label}")
    host = cisignal.host_of(job.get("runner_name"), hosts)
    if host is not None:
        scopes.append(f"host:{host}")
    return scopes


def attempt_incident(
    run_gh: RunGh, run_id: int, attempt: int, hosts: dict[str, list[str]]
) -> str | None:
    """The scope of the incident a failed job of this attempt ran into, or None (#1521).

    A failed job ran into an incident when its run time (`started_at` to
    `completed_at` in the jobs API) overlaps an incident of a scope it ran
    under in this machine's incident history (cisignal.in_incident).
    """
    jobs = _attempt_jobs(run_gh, run_id, attempt)
    for job in jobs or []:
        if not isinstance(job, dict) or job.get("conclusion") not in cisignal.FAILED_CONCLUSIONS:
            continue
        for scope in _job_scopes(job, hosts):
            if cisignal.in_incident(scope, job.get("started_at"), job.get("completed_at")):
                return scope
    return None


def count(
    head: str,
    coord_dir: Path,
    run_gh: RunGh | None = None,
    runs: list[dict[str, Any]] | None = None,
) -> tuple[int, "tuple[int, int, str] | None"]:
    """(reruns used, the exempt rerun) of this commit, from the records and from GitHub.

    The exempt rerun is (run, attempt, scope): the one rerun of this commit
    whose attempt ran into a CI incident, which uses no budget (#1521). At most
    one rerun per commit is exempt. With no usable incident signal nothing is
    exempt: an exemption needs an incident as evidence (and `host:` scopes need
    the signal's `hosts` table). `runs` is the run list of the commit when the
    caller has it already. Raises RerunsError when a source cannot be read.
    """
    command = run_gh or _default_run_gh
    from_records = reruns_in_records(read_records(coord_dir / CI_RERUNS_FILE), head)
    listed = runs if runs is not None else list_runs(head, command)
    verdicts: dict[tuple[int, int], bool] = {}
    earlier_verdicts: dict[tuple[int, int], bool] = {}

    def really_ran(run: int, attempt: int) -> bool:
        if (run, attempt) not in verdicts:
            verdicts[(run, attempt)] = attempt_ran(command, run, attempt)
        return verdicts[(run, attempt)]

    def ran_earlier(run: int, attempt: int) -> bool:
        if (run, attempt) not in earlier_verdicts:
            earlier_verdicts[(run, attempt)] = earlier_attempt_ran(command, run, attempt)
        return earlier_verdicts[(run, attempt)]

    def is_rerun(run: int, attempt: int) -> bool:
        # A restore of a run that had not run yet is not a rerun (#2138).
        return really_ran(run, attempt) and ran_before(ran_earlier, run, attempt)

    seen = {key for key in attempts_on_github(listed) if is_rerun(*key)}
    github_runs = {run for run, _attempt in seen}
    for run, attempt in from_records:
        # A record without an attempt (old shape) is the same rerun as the
        # attempt GitHub shows for that run.
        if attempt is None:
            if run not in github_runs:
                seen.add((run, attempt))
        # A record names an attempt: it counts unless GitHub shows that
        # attempt was cancelled before anything started, or that it restored
        # a run none of whose earlier attempts had run.
        elif run < 0 or is_rerun(run, attempt):
            seen.add((run, attempt))

    exempt: tuple[int, int, str] | None = None
    candidates = sorted(
        (run, attempt) for run, attempt in seen if attempt is not None and run >= 0
    )
    signal = cisignal.read_signal() if candidates else None
    if signal is not None:
        for run, attempt in candidates:
            scope = attempt_incident(command, run, attempt, signal.get("hosts", {}))
            if scope is not None:
                exempt = (run, attempt, scope)
                break
    return len(seen) - (1 if exempt else 0), exempt


def reruns_used(
    head: str,
    coord_dir: Path,
    run_gh: RunGh | None = None,
    runs: list[dict[str, Any]] | None = None,
) -> int:
    """How many reruns this commit has used, from the records and from GitHub.

    A rerun whose attempt ran into a CI incident is not counted, once per
    commit (see count). Raises RerunsError when a source cannot be read.
    """
    return count(head, coord_dir, run_gh, runs)[0]


def limit_used(
    head: str,
    coord_dir: Path,
    run_gh: RunGh | None = None,
    runs: list[dict[str, Any]] | None = None,
) -> bool:
    """True when this commit has no rerun left."""
    return reruns_used(head, coord_dir, run_gh, runs) >= RERUN_LIMIT


# --- command line -----------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="reruns.py",
        description="Read-only: may this commit be rerun again?",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check", help="exit 1 with `rerun-limit` when the commit has no rerun left")
    check.add_argument("--head", required=True, help="the commit sha")
    check.add_argument("--coord-dir", type=Path, default=None, help="the coordination directory")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    coord = args.coord_dir if args.coord_dir is not None else default_coord_dir(Path.cwd())
    try:
        used = reruns_used(args.head, coord)
    except RerunsError as exc:
        sys.stderr.write(f"reruns.py: {exc}\n")
        return 2
    if used >= RERUN_LIMIT:
        print(f"rerun-limit: {args.head} was rerun {used} time(s); the limit is {RERUN_LIMIT}")
        return 1
    print(f"ok: {args.head} was rerun {used} time(s); the limit is {RERUN_LIMIT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
