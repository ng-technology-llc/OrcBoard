#!/usr/bin/env python3
"""The lead's one way to rerun a failed CI run by hand (#1517).

    rerun.py <run-id> [--issue N] [--pr N] [--wait [--ci-incident-max-wait SECONDS]]

It reruns only the failed jobs (`gh run rerun <run-id> --failed`), and only
when the commit still has a rerun left in reruns.py's shared budget (#1516).
lead-guard.py denies the lead's own `gh run rerun` and the rerun endpoints of
`gh api`, and points here instead. This script calls gh via the base
`github.call`, which the guard does not see.

Order of work:
  1. read the run's head sha and latest attempt (`gh run view --json`);
  2. ask reruns.py whether the commit may be rerun again; when the limit is
     used up (「已用完」), or the count cannot be read, print one line and do
     nothing. A rerun whose attempt ran into a CI incident is not counted,
     once per commit (#1521);
  3. read the failed files from the failed log;
  4. refuse when every failed file is on one open fix ticket's `## 修的测试`
     and none is in the PR's diff (the PR is --pr, or the one open PR of the
     run's branch): print "等 #<修复单> 合入" and do nothing (#1518);
  5. look at the CI incident lights (cisignal.py, #1520): when a failed job
     of the run ran under a lit light (`pool:<label>`, `host:<machine>`, or
     `app`), refuse and name the light; when the failed attempt is the
     commit's exempt rerun, the line says it ran into an incident, is not
     counted, and may be rerun once the light is out (#1521). With --wait, wait for it to go out
     (at most --ci-incident-max-wait, 45 minutes), then go through steps 2-5
     again, so a rerun somebody ran meanwhile is seen; still lit at the end:
     exit 3. An unreadable or stale signal lets the rerun go ahead;
  6. `gh run rerun <run-id> --failed`;
  7. after that succeeds, append one `kind: manual` record to
     ci-reruns.json (reruns.append_records, under its lock). When no attempt
     of the run had really run yet (CI was yielded before it started), the
     rerun is a restore (#2138): it uses no budget, its record carries
     `"restore": true` and no files, and the line says so.

It prints one line (plus one when the incident signal cannot be read; on a
read-only instance, the base prints a `readonly: refused ...` line before
the `拒绝：...` line) and never prints the log. Exit codes: 0 rerun started
and recorded; 1 refused, or the rerun or its record failed; 2 the count
could not be read, so nothing ran; 3 the incident light stayed on for the
whole --wait.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import _product  # noqa: E402
from orc.base import github  # noqa: E402

import cisignal  # noqa: E402
import reruns as lead_reruns  # noqa: E402
import relay as lead_relay  # noqa: E402
from coordfile import default_coord_dir  # noqa: E402

RunCmd = lead_reruns.RunCmd
CI_INCIDENT_MAX_WAIT = 2700.0
CI_INCIDENT_POLL = 60.0


class Refused(Exception):
    """The rerun must not start; the message is the one line to print."""

    def __init__(self, message: str, code: int = 1) -> None:
        super().__init__(message)
        self.code = code


def _first_line(text: str) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()
    return ""


def run_gh(args: list[str]) -> github.Result | subprocess.CompletedProcess[str]:
    """Call gh via the base github.call; map GitHubError to exit code 1."""
    try:
        return github.call(args, timeout=120)
    except github.GitHubError as exc:
        return subprocess.CompletedProcess(list(args), 1, "", str(exc))


def run_view(run_cmd: RunCmd, run_id: int) -> tuple[str, int]:
    """(head sha, latest attempt) of the run."""
    res = run_gh(["run", "view", str(run_id), "--json", "headSha,attempt"])
    if res.returncode != 0:
        raise Refused(f"拒绝：读不到 run {run_id}（{_first_line(res.stderr) or 'gh 失败'}），没有重跑。")
    try:
        parsed = json.loads(res.stdout)
    except json.JSONDecodeError:
        parsed = None
    head = parsed.get("headSha") if isinstance(parsed, dict) else None
    attempt = lead_reruns._as_int(parsed.get("attempt")) if isinstance(parsed, dict) else None
    if not isinstance(head, str) or not head or attempt is None or attempt < 1:
        raise Refused(f"拒绝：run {run_id} 的提交或尝试次数读不出来，没有重跑。", code=2)
    return head, attempt


def source_of(head: str, coord_dir: Path) -> str:
    """Who used the budget last, in words the lead can read: 手工 or 接力, and when."""
    try:
        records = lead_reruns.read_records(coord_dir / lead_reruns.CI_RERUNS_FILE)
    except lead_reruns.RerunsError:
        return "来源读不出来"
    mine = [record for record in records if record.get("head") == head]
    if not mine:
        return "GitHub 上已有重跑，没有记录"
    last = mine[-1]
    kind = "手工" if last.get("kind") == "manual" else "接力"
    at = str(last.get("at") or "")
    try:
        when = datetime.fromisoformat(at).astimezone().strftime("%m-%d %H:%M")
    except ValueError:
        when = "时间不明"
    return f"{kind} {when}"


def failed_files(run_cmd: RunCmd, run_id: int, head: str) -> list[str]:
    """Tracked files named by the run's failure lines; [] when the log cannot be read."""
    log_res = run_gh(["run", "view", str(run_id), "--log-failed"])
    if log_res.returncode != 0:
        return []
    tree_res = run_cmd(["git", "ls-tree", "-r", "--name-only", head])
    if tree_res.returncode != 0:
        return []
    tracked = [line.strip() for line in tree_res.stdout.splitlines() if line.strip()]
    return lead_relay.failed_paths_in_log(tracked, log_res.stdout)


def pr_of_run(run_cmd: RunCmd, run_id: int) -> int | None:
    """The one open pull request the run's branch belongs to; None when unclear."""
    view = run_gh(["run", "view", str(run_id), "--json", "headBranch"])
    if view.returncode != 0:
        return None
    try:
        branch = json.loads(view.stdout).get("headBranch")
    except (json.JSONDecodeError, AttributeError):
        return None
    if not isinstance(branch, str) or not branch:
        return None
    listed = run_gh(
        ["pr", "list", "--head", branch, "--state", "open", "--json", "number"]
    )
    if listed.returncode != 0:
        return None
    try:
        rows = json.loads(listed.stdout)
    except json.JSONDecodeError:
        return None
    numbers = [lead_reruns._as_int(row.get("number")) for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []
    return numbers[0] if len(numbers) == 1 and numbers[0] is not None else None


def covering_fix_ticket(
    run_cmd: RunCmd, run_id: int, files: list[str], issue: int | None, pr: int | None
) -> int | None:
    """The open fix ticket that covers every failed file, or None (#1518).

    Without --pr the PR is found from the run's branch (the lead calls
    `rerun.py <run-id>`); when that is not one open PR, or its diff cannot be
    read, nothing is refused. A failed file the PR changes may be the PR's own
    fault, so it is rerun as before. The ticket named by --issue is its own: a
    fix never waits for itself.
    """
    if not files:
        return None
    if pr is None:
        pr = pr_of_run(run_cmd, run_id)
    if pr is None:
        return None
    diff_res = run_gh(["pr", "diff", str(pr), "--name-only"])
    if diff_res.returncode != 0:
        return None
    diff_files = {line.strip() for line in diff_res.stdout.splitlines() if line.strip()}
    if any(path in diff_files for path in files):
        return None
    return lead_relay.open_fix_ticket_covering(run_cmd, files, own_issue=issue)


def _may_rerun(
    run_id: int, head: str, coord_dir: Path, issue: int | None, pr: int | None, run_cmd: RunCmd
) -> tuple[list[str], "tuple[int, int, str] | None", int]:
    """Steps 2-4: the budget and the fix tickets.

    Returns the failed files, the commit's exempt rerun (reruns.count, #1521)
    and the reruns used so far, or raises Refused.
    """
    try:
        used, exempt = lead_reruns.count(head, coord_dir, run_cmd)
    except lead_reruns.RerunsError as exc:
        raise Refused(f"拒绝：这个提交的重跑次数读不出来（{exc}），没有重跑。", code=2)
    if used >= lead_reruns.RERUN_LIMIT:
        raise Refused(
            f"拒绝：这个提交已重跑过 {used} 次（{source_of(head, coord_dir)}），名额已用完：读日志、派修复，不再重跑。"
        )

    files = failed_files(run_cmd, run_id, head)
    fix = covering_fix_ticket(run_cmd, run_id, files, issue, pr)
    if fix is not None:
        raise Refused(f"拒绝：失败的测试文件都在开着的 #{fix} 的「修的测试」里，没有重跑：等 #{fix} 合入。")
    return files, exempt, used


def is_restore(run_cmd: RunCmd, run_id: int, attempt: int) -> bool:
    """True when no attempt of the run up to `attempt` really ran (#2138).

    Every attempt so far was cancelled before anything in it ran or finished
    (CI was yielded), so the next attempt gives the yielded check back: a
    restore. Same rule as reruns.count (earlier_attempt_ran).
    """
    return not lead_reruns.ran_before(
        lambda run, number: lead_reruns.earlier_attempt_ran(run_cmd, run, number), run_id, attempt + 1
    )


def rerun(
    run_id: int,
    coord_dir: Path,
    issue: int | None,
    pr: int | None,
    run_cmd: RunCmd,
    *,
    wait: bool = False,
    max_wait: float = CI_INCIDENT_MAX_WAIT,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    """Rerun the failed jobs of run_id and record it. Returns the one line to print."""
    waited_from: float | None = None
    while True:
        # Read again on every pass: while --wait sleeps, someone else may
        # rerun the run, and the restore check needs its latest attempt.
        head, attempt = run_view(run_cmd, run_id)
        files, exempt, used = _may_rerun(run_id, head, coord_dir, issue, pr, run_cmd)
        light = cisignal.light_for_runs(
            [(run_id, attempt)],
            lambda run, number: lead_reruns.attempt_job_runners(run_cmd, run, number),
            log=print,
        )
        if light is None:
            break
        lit = cisignal.describe(light)
        if not wait:
            if exempt is not None and exempt[:2] == (run_id, attempt):
                raise Refused(
                    f"拒绝：这次失败撞上事故 {exempt[2]}，不计数，可以重跑：事故灯 {lit} 还亮着，"
                    "灯灭了再跑，或在后台用 --wait 等。"
                )
            raise Refused(
                f"拒绝：失败的任务对上了亮着的事故灯 {lit}，没有重跑：灯灭了再跑，或在后台用 --wait 等。"
            )
        now = clock()
        if waited_from is None:
            waited_from = now
        left = waited_from + max_wait - now
        if left <= 0:
            raise Refused(
                f"事故灯 {max_wait / 60:g} 分钟未灭：找 CI 管理员或叫醒 Owner（{lit}），没有重跑。", code=3
            )
        sleep(min(CI_INCIDENT_POLL, left))
    restore = is_restore(run_cmd, run_id, attempt)
    res = run_gh(["run", "rerun", str(run_id), "--failed"])
    new_attempt = attempt + 1
    if res.returncode != 0:
        raise Refused(f"拒绝：gh run rerun 失败（{_first_line(res.stderr) or 'gh 失败'}），没有重跑。")

    entry: dict[str, Any] = {
        "kind": "manual",
        "attempt": new_attempt,
        # A restore's failed files say nothing about them (#2138).
        "files": [] if restore else files,
        "issue": issue,
        "pr": pr,
        "head": head,
        "run": run_id,
        "at": datetime.now(timezone.utc).isoformat(),
    }
    if restore:
        entry[lead_reruns.RESTORE_KEY] = True
    try:
        # An empty file list skips reruns' repeat check: a manual rerun is
        # recorded whatever failed before; the budget check above is the gate.
        decision, _ = lead_reruns.append_records(coord_dir, [], [entry])
        error = "" if decision == "appended" else "ci-reruns.json 读不出来"
    except OSError as exc:
        error = f"写入失败：{exc}"
    if error:
        raise Refused(
            f"已重跑 run {run_id}（第 {new_attempt} 次尝试），但没能记入 ci-reruns.json（{error}）：别再重跑，先修记录文件。"
        )
    if restore:
        return f"已重跑 run {run_id} 的失败任务（第 {new_attempt} 次尝试），记为手工重跑；补跑让掉的检查，不占名额。"
    left = max(0, lead_reruns.RERUN_LIMIT - used - 1)
    budget = "这个提交的重跑次数已用完" if left == 0 else f"这个提交还能重跑 {left} 次"
    return f"已重跑 run {run_id} 的失败任务（第 {new_attempt} 次尝试），记为手工重跑；{budget}。"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="rerun.py",
        description="Rerun the failed jobs of a CI run by hand, through the commit's rerun budget.",
    )
    parser.add_argument("run_id", type=int, help="the workflow run id (gh run list shows it)")
    parser.add_argument("--issue", type=int, default=None, help="the issue this rerun serves, for the record")
    parser.add_argument("--pr", type=int, default=None, help="the pull request this rerun serves, for the record")
    parser.add_argument(
        "--wait",
        action="store_true",
        help="when a CI incident light holds the run, wait for it to go out (run it in the background)",
    )
    parser.add_argument(
        "--ci-incident-max-wait",
        type=float,
        default=CI_INCIDENT_MAX_WAIT,
        metavar="SECONDS",
        help="how long --wait waits for the light (default 2700, 45 minutes); then exit 3",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    coord = default_coord_dir(Path.cwd())
    try:
        line = rerun(
            args.run_id,
            coord,
            args.issue,
            args.pr,
            lead_reruns._default_run_cmd,
            wait=args.wait,
            max_wait=args.ci_incident_max_wait,
        )
    except Refused as exc:
        print(str(exc))
        return exc.code
    print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
