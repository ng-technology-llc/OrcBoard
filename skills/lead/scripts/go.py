#!/usr/bin/env python3
"""Start and wait for a routine implement ticket (issue #750, #905).

go.py start --prefix <p> --issue <N> [--skip-gate <reason>] [--request <R>]
         [--no-tests-first <reason>] [--fixes-main-red] [--pin ROLE=AGENT ...] [--pick ROLE=AGENT ...]
         [--coord-dir <dir>]
go.py fix-main-red --issue <N> [--coord-dir <dir>]
go.py wait [--any] [--issue <N> ...] [--research <N> ...] [--since <iso>]
         [--coord-dir <dir>] [--interval <seconds>] [--no-relay-timeout <seconds>]

`start` reads the project settings from <coord-dir>/dispatch.json, reads the
risk line from the issue, runs `ticket-gate.py --check <N> --coord-dir <dir>
--prefix <prefix>`, creates the worktree from origin/<target>, and then calls
`roles.py dispatch`. If ticket-gate exits non-zero, `start` prints the gate
output, prints `refused: #<N> 未过闸（要强派加 --skip-gate "<理由>"）`, and exits 3
without creating the worktree or dispatching. `--skip-gate "<reason>"` (non-empty)
bypasses the gate block, appends a decision line to <coord-dir>/decisions.md upon
dispatch returncode 0, and prints `gate-skipped: #<N>`. `--fixes-main-red` is
treated as `--skip-gate "修主干红"`. An optional non-empty `deploy_check_cmd` string in
dispatch.json is passed as `--deploy-check-cmd`; absent or null passes nothing.
Each `--pin ROLE=AGENT` and `--pick ROLE=AGENT` is appended to that
command. Only high-risk tickets start at test-writer; low- and normal-risk
tickets start straight at the implementer. `--no-tests-first "<reason>"` is
passed on to `roles.py dispatch` unchanged (redundant with a note for low/normal
risk; refused for high risk). Dispatch output and exit code pass through unchanged. `--request <R>` then runs
`requests.py update --id <R> --issue <N>` with the same `--coord-dir` when
dispatch returns 0. A failed update prints `request-not-linked:` and does not
change that exit code. Dispatch failure does not link. An update whose output
still shows `unplanned` prints `request-still-unplanned:`. Without `--request`,
when dispatch returns 0 for an issue whose first paragraph starts with
`来源：Owner` or `来源：R<number>` and no record in `<coord-dir>/requests.json` lists `<N>` in
`issues`, `start` prints `request-unlinked:` without changing that exit code.
`--fixes-main-red` runs `fix-main-red` before creating the worktree and stops
when that exits non-zero.

`fix-main-red` writes the issue number into an empty `fix_issue` and leaves
every other key. It refuses a different issue number and an unreadable
marker, and it does not change the file in those cases.

`wait` polls <coord-dir>/relay-<N>.json until each listed relay reaches a
terminal step or its file disappears. A relay that never writes its file is
gone at once when GitHub reports the issue closed, and otherwise gone after
`--no-relay-timeout` seconds (default 300) while the issue is still open.
When any listed relay reaches `merged`, `wait` runs a full gate (`ticket-gate.py
--coord-dir <dir>`) after the relay lines and forwards its `startable:`,
`review-needed:`, `wait:`, and `missing:` lines; a gate failure prints
`gate-error: <first line>`. The exit code is unchanged.
After the relay (and gate) lines it prints the `main-red` marker, then the `deploy-red`
marker, each only when the file exists. `--any` returns when any listed relay
or any research delivery has arrived. `--research` asks `gh` for comments
created after the required `--since`. At least one of `--issue` and
`--research` is required. No command here deletes a worktree, a branch, or a
file.
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import _product  # noqa: E402
from orc.base import github  # noqa: E402

SKILL_DIR = SCRIPT_DIR.parent
ROLES_SCRIPT = SCRIPT_DIR / "roles.py"
REQUESTS_SCRIPT = SCRIPT_DIR / "requests.py"
TICKET_GATE_SCRIPT = SCRIPT_DIR / "ticket-gate.py"
IMPLEMENT_BRIEF = SKILL_DIR / "briefs" / "implement.md"

DISPATCH_KEYS = ("repo", "target", "worktree_root")
RISK_LEVELS = {"低": "low", "普通": "normal", "高": "high"}
RISK_LINE = re.compile(r"^风险[：:]\s*(低|普通|高)", re.MULTILINE)
# ticket-gate.py reads the same two forms: the old one, and a bare request number (#2754).
OWNER_SOURCE_LINE = re.compile(r"^来源[：:]\s*(Owner|R[0-9]+(?![0-9A-Za-z_]))")
PARAGRAPH_BREAK = re.compile(r"\r?\n\s*\r?\n")
TERMINAL_STEPS = ("merged", "woken")
NO_RELAY_TIMEOUT = 300.0
GATE_FORWARD_PREFIXES = ("startable:", "review-needed:", "wait:", "missing:")
DECISIONS_FILE = "decisions.md"
DISPATCH_PAUSED_FILE = "dispatch-paused.json"


def default_coord_dir() -> Path:
    # Same resolution as the other lead scripts; imported only when needed.
    from coordfile import default_coord_dir as resolve

    return resolve(Path.cwd())


def load_dispatch(coord_dir: Path) -> dict[str, Any] | None:
    path = coord_dir / "dispatch.json"
    if not path.is_file():
        print(f"missing: dispatch.json 文件不存在 {path}")
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("missing: dispatch.json 不是合法的 JSON")
        return None
    if not isinstance(data, dict):
        print("missing: dispatch.json 顶层必须是对象")
        return None
    for key in DISPATCH_KEYS:
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            print(f"missing: dispatch.json {key}")
            return None
    if "fast_check_cmd" not in data:
        print("missing: dispatch.json fast_check_cmd")
        return None
    fast_check = data["fast_check_cmd"]
    if fast_check is not None and not isinstance(fast_check, str):
        print("missing: dispatch.json fast_check_cmd（须为字符串或 null）")
        return None
    # Optional: an absent key means null, so older dispatch.json files stay valid.
    deploy_check = data.get("deploy_check_cmd")
    if deploy_check is not None and not isinstance(deploy_check, str):
        print("missing: dispatch.json deploy_check_cmd（须为字符串或 null）")
        return None
    # Optional: absent means off. roles.py and relay.py turn it into the guard environment (#2753).
    if data.get("privacy", "off") not in ("off", "required"):
        print("missing: dispatch.json privacy（须为 off 或 required）")
        return None
    return data


def read_issue_body(repo: str, issue: int) -> str | None:
    try:
        res = github.call(
            ["issue", "view", str(issue), "--repo", repo, "--json", "body"],
            timeout=None,
        )
    except github.GitHubError:
        return None
    if res.returncode != 0:
        return None
    try:
        body = json.loads(res.stdout).get("body")
    except (ValueError, AttributeError):
        return None
    return body if isinstance(body, str) else None


def parse_risk(body: str) -> str | None:
    match = RISK_LINE.search(body)
    if match is None:
        return None
    return RISK_LEVELS[match.group(1)]


def read_risk(repo: str, issue: int) -> str | None:
    body = read_issue_body(repo, issue)
    if body is None:
        return None
    return parse_risk(body)


def owner_source(body: str) -> str | None:
    """Return `Owner` or `R<number>` when the first non-empty paragraph starts with that 来源：."""
    for block in PARAGRAPH_BREAK.split(body):
        stripped = block.strip()
        if stripped:
            match = OWNER_SOURCE_LINE.match(stripped)
            return match.group(1) if match else None
    return None


def issue_linked_in_requests(coord_dir: Path, issue: int) -> bool:
    """Return True when any entry in coord_dir/requests.json lists issue in its issues."""
    path = coord_dir / "requests.json"
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    rows = data.get("requests")
    if not isinstance(rows, list):
        return False
    for row in rows:
        if not isinstance(row, dict):
            continue
        issues = row.get("issues")
        if not isinstance(issues, list):
            continue
        if any(isinstance(n, int) and not isinstance(n, bool) and n == issue for n in issues):
            return True
    return False


def branch_exists(branch: str) -> bool:
    res = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        capture_output=True,
        text=True,
    )
    return res.returncode == 0


def implement_prompt(repo: str, issue: int, branch: str, worktree: Path, target: str) -> str:
    return (
        f"你是 implement 工人。先读 {IMPLEMENT_BRIEF} 并严格照做。"
        f"参数：ISSUE=#{issue}（仓库 {repo}）；BRANCH={branch}；"
        f"WORKTREE={worktree}；TARGET={target}。"
    )


def fix_issue_text(value: Any) -> str | None:
    """Return the issue number, or None when `fix_issue` is empty.

    Empty is a missing value, null, or a blank string. A leading `#` is
    ignored, matching the way relay compares the field.
    """
    if value is None:
        return None
    text = str(value).strip().lstrip("#")
    if text == "":
        return None
    return text


def write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    """Replace path with data. A failed write leaves the previous file in place."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".main-red-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def command_fix_main_red(issue: int, coord_dir: Path) -> int:
    path = coord_dir / "main-red"
    if not path.is_file():
        print("missing: main-red")
        return 1
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("failed: main-red unreadable")
        return 1
    if not isinstance(data, dict):
        print("failed: main-red unreadable")
        return 1
    wanted = str(issue)
    current = fix_issue_text(data.get("fix_issue"))
    if current is not None and current != wanted:
        print(f"refused: main-red fix_issue=#{current}")
        return 1
    if current != wanted:
        data["fix_issue"] = wanted
        write_json_atomic(path, data)
    print(f"main-red: fix_issue=#{wanted}")
    return 0


def first_output_line(*streams: str, default: str = "requests.py failed") -> str:
    for text in streams:
        for line in text.splitlines():
            stripped = line.strip()
            if stripped:
                return stripped
    return default


def append_decision(coord_dir: Path, line: str) -> None:
    decisions = coord_dir / DECISIONS_FILE
    prefix = ""
    if decisions.is_file():
        content = decisions.read_text(encoding="utf-8")
        if content and not content.endswith("\n"):
            prefix = "\n"
    with open(decisions, "a", encoding="utf-8") as handle:
        handle.write(f"{prefix}{line}\n")


def output_says_unplanned(request_id: str, *streams: str) -> bool:
    for text in streams:
        for line in text.splitlines():
            parts = line.split()
            for index, part in enumerate(parts[:-1]):
                if part == request_id and parts[index + 1] == "unplanned":
                    return True
    return False


def link_request(request_id: str, issue: int, coord_dir: Path) -> None:
    command = [
        sys.executable,
        str(REQUESTS_SCRIPT),
        "update",
        "--id",
        request_id,
        "--issue",
        str(issue),
        "--coord-dir",
        str(coord_dir),
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True)
    except OSError as exc:
        print(f"request-not-linked: {request_id} #{issue} {first_output_line(str(exc))}")
        return
    if result.returncode != 0:
        reason = first_output_line(result.stderr, result.stdout)
        print(f"request-not-linked: {request_id} #{issue} {reason}")
        return
    if output_says_unplanned(request_id, result.stdout, result.stderr):
        print(f"request-still-unplanned: {request_id}")


def read_dispatch_paused(coord_dir: Path) -> dict[str, Any]:
    """Read <coord-dir>/dispatch-paused.json; malformed or unreadable files fail closed."""
    path = Path(coord_dir) / DISPATCH_PAUSED_FILE
    try:
        raw_text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if path.is_symlink():
            return {
                "paused": True,
                "pause_merge": True,
                "reason": "dispatch-paused.json broken symlink",
                "paused_at": "",
                "by": "",
                "error": "broken symlink",
            }
        return {
            "paused": False,
            "pause_merge": False,
            "reason": "",
            "paused_at": "",
            "by": "",
            "error": None,
        }
    except (OSError, UnicodeDecodeError) as exc:
        return {
            "paused": True,
            "pause_merge": True,
            "reason": f"dispatch-paused.json unreadable: {exc}",
            "paused_at": "",
            "by": "",
            "error": str(exc),
        }

    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        return {
            "paused": True,
            "pause_merge": True,
            "reason": f"dispatch-paused.json malformed: {exc}",
            "paused_at": "",
            "by": "",
            "error": str(exc),
        }
    if not isinstance(data, dict):
        return {
            "paused": True,
            "pause_merge": True,
            "reason": "dispatch-paused.json must be a JSON object",
            "paused_at": "",
            "by": "",
            "error": "not an object",
        }

    paused = data.get("paused", False)
    pause_merge = data.get("pause_merge", False)
    if not isinstance(paused, bool) or not isinstance(pause_merge, bool):
        return {
            "paused": True,
            "pause_merge": True,
            "reason": "dispatch-paused.json paused flags must be booleans",
            "paused_at": "",
            "by": "",
            "error": "invalid boolean",
        }
    return {
        "paused": paused,
        "pause_merge": pause_merge,
        "reason": str(data.get("reason") or "").strip(),
        "paused_at": str(data.get("paused_at") or "").strip(),
        "by": str(data.get("by") or "").strip(),
        "error": None,
    }


def command_start(
    prefix: str,
    issue: int,
    coord_dir: Path,
    request: str | None = None,
    fixes_main_red: bool = False,
    skip_gate: str | None = None,
    pins: list[str] | None = None,
    picks: list[str] | None = None,
    no_tests_first: str | None = None,
) -> int:
    if skip_gate is not None and not skip_gate.strip():
        print("invalid: --skip-gate 理由不能为空")
        return 2
    if no_tests_first is not None and not no_tests_first.strip():
        print("invalid: --no-tests-first 理由不能为空")
        return 2

    pause_state = read_dispatch_paused(coord_dir)
    if pause_state["paused"]:
        detail = f": {pause_state['reason']}" if pause_state["reason"] else ""
        print(f"refused: dispatch paused (dispatch_paused){detail}")
        return 4

    config = load_dispatch(coord_dir)
    if config is None:
        return 1
    repo = config["repo"]
    target = config["target"]
    worktree_root = config["worktree_root"]
    fast_check = config["fast_check_cmd"] or None
    deploy_check = config.get("deploy_check_cmd") or None

    body = read_issue_body(repo, issue)
    risk = parse_risk(body) if body is not None else None
    if risk is None:
        print(f"missing: #{issue} 风险")
        return 1
    source = owner_source(body)

    effective_skip = (
        skip_gate if skip_gate is not None else ("修主干红" if fixes_main_red else None)
    )

    gate_command = [
        sys.executable,
        str(TICKET_GATE_SCRIPT),
        "--check",
        str(issue),
        "--coord-dir",
        str(coord_dir),
        "--prefix",
        prefix,
    ]
    try:
        gate_res = subprocess.run(gate_command, capture_output=True, text=True)
    except OSError as exc:
        gate_first = first_output_line(str(exc), default="")
        if effective_skip is None:
            sys.stderr.write(f"{exc}\n")
            print(f'refused: #{issue} 未过闸（要强派加 --skip-gate "<理由>"）')
            return 3
    else:
        gate_first = first_output_line(gate_res.stdout, gate_res.stderr, default="")
        if gate_res.returncode != 0 and effective_skip is None:
            if gate_res.stdout:
                sys.stdout.write(gate_res.stdout)
                if not gate_res.stdout.endswith("\n"):
                    sys.stdout.write("\n")
            if gate_res.stderr:
                sys.stderr.write(gate_res.stderr)
            print(f'refused: #{issue} 未过闸（要强派加 --skip-gate "<理由>"）')
            return 3

    worktree = Path(worktree_root) / f"{prefix}-x{issue}"
    branch = f"issue-{issue}"
    if worktree.exists():
        print(f"exists: worktree {worktree}")
        return 1
    if branch_exists(branch):
        print(f"exists: branch {branch}")
        return 1

    if fixes_main_red:
        marked = command_fix_main_red(issue, coord_dir)
        if marked != 0:
            return marked

    fetch = subprocess.run(["git", "fetch", "origin", target])
    if fetch.returncode != 0:
        print(f"failed: git fetch origin {target}")
        return 1
    add = subprocess.run(
        ["git", "worktree", "add", "-b", branch, str(worktree), f"origin/{target}"]
    )
    if add.returncode != 0:
        print(f"failed: git worktree add {worktree}")
        return 1

    command = [
        sys.executable,
        str(ROLES_SCRIPT),
        "dispatch",
        "implement",
        "--new-tab",
        "--prefix",
        prefix,
        "--issue",
        str(issue),
        "--cwd",
        str(worktree),
        "--risk",
        risk,
        "--prompt",
        implement_prompt(repo, issue, branch, worktree, target),
        "--relay",
        "--target",
        target,
        "--worktree-root",
        worktree_root,
        "--gate-passed",
    ]
    if effective_skip is not None:
        command += ["--skip-gate", effective_skip]
    if fast_check is not None:
        command += ["--fast-check-cmd", fast_check]
    if deploy_check is not None:
        command += ["--deploy-check-cmd", deploy_check]
    if no_tests_first is not None:
        command += ["--no-tests-first", no_tests_first]
    for pin in pins or []:
        command += ["--pin", pin]
    for pick in picks or []:
        command += ["--pick", pick]
    returncode = subprocess.run(command).returncode
    if returncode != 0:
        print(f"kept worktree: {worktree}（派工失败，worktree 与分支已保留，未删除）")
        return returncode
    if effective_skip is not None:
        stamped = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z").strip()
        append_decision(
            coord_dir,
            f"- {stamped} #{issue} 跳过闸派出：{effective_skip}；闸：{gate_first}",
        )
        print(f"gate-skipped: #{issue}")
    if request:
        link_request(request, issue, coord_dir)
    elif source and not issue_linked_in_requests(coord_dir, issue):
        request_id = "<R>" if source == "Owner" else source
        print(
            f"request-unlinked: #{issue} 来源是 {source}，没挂到交办事项；"
            f"用 requests.py update --id {request_id} --issue {issue} 挂上"
        )
    return returncode


def read_step(path: Path) -> str | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    step = data.get("step")
    return step if isinstance(step, str) else None


def parse_since(value: str) -> datetime | None:
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        # GitHub comment times are UTC. A since value with no offset is UTC too.
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def read_wait_repo(coord_dir: Path) -> str | None:
    path = coord_dir / "dispatch.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    repo = data.get("repo")
    if not isinstance(repo, str) or not repo.strip():
        return None
    return repo


def fetch_comments(repo: str, issue: int) -> list[Any] | None:
    try:
        res = github.call(
            ["issue", "view", str(issue), "--repo", repo, "--json", "comments"],
            timeout=None,
        )
    except github.GitHubError:
        return None
    if res.returncode != 0:
        return None
    try:
        payload = json.loads(res.stdout)
    except ValueError:
        return None
    if not isinstance(payload, dict):
        return None
    comments = payload.get("comments")
    if not isinstance(comments, list):
        return None
    return comments


def issue_is_closed(repo: str | None, issue: int) -> bool:
    """Ask GitHub once whether the issue is closed. Any failure counts as open."""
    if repo is None:
        return False
    try:
        res = github.call(
            ["api", f"repos/{repo}/issues/{issue}", "--jq", ".state"],
            timeout=None,
        )
    except github.GitHubError:
        return False
    return res.returncode == 0 and res.stdout.strip() == "closed"


def earliest_delivery(comments: list[Any], since: datetime) -> str | None:
    """Return the first line of the earliest delivery strictly after `since`.

    The cutoff is the research worker's dispatch time. A comment created
    before this wait started still counts.
    """
    chosen: tuple[datetime, int, str] | None = None
    for index, comment in enumerate(comments):
        if not isinstance(comment, dict):
            continue
        created = comment.get("createdAt")
        body = comment.get("body")
        if not isinstance(created, str) or not isinstance(body, str):
            continue
        when = parse_since(created)
        if when is None or when <= since:
            continue
        lines = body.splitlines()
        if not lines:
            continue
        first = lines[0]
        if not first.startswith(("RESEARCH DONE", "BLOCKED")):
            continue
        candidate = (when, index, first)
        if chosen is None or candidate < chosen:
            chosen = candidate
    if chosen is None:
        return None
    return chosen[2]


def poll_until(
    coord_dir: Path,
    issues: list[int],
    interval: float,
    sleep: Callable[[float], None] = time.sleep,
    *,
    any_mode: bool = False,
    research: list[int] | None = None,
    since: datetime | None = None,
    repo: str | None = None,
    read_comments: Callable[[str, int], list[Any] | None] | None = None,
    no_relay_timeout: float = NO_RELAY_TIMEOUT,
    issue_closed: Callable[[str | None, int], bool] | None = None,
    clock: Callable[[], float] = time.monotonic,
    notes: dict[int, str] | None = None,
) -> tuple[dict[int, str], dict[int, str]]:
    """Poll relays and research issues.

    Relay values are `merged`, `woken`, or `gone`. A missing relay file counts
    as gone once it has been seen. A relay that never wrote its file is looked
    up on GitHub once: a closed issue is gone at once, and an open or unknown
    one is gone after `no_relay_timeout` seconds. The reason for such a gone
    goes into `notes` when given. Research values are the first line of the
    delivering comment. A failed comment read is not a delivery and does not
    stop the wait.
    """
    research_issues = list(research or [])
    if research_issues and (since is None or repo is None):
        raise ValueError("research wait requires since and repo")
    if not issues and not research_issues:
        return {}, {}
    reader = read_comments or fetch_comments
    checker = issue_closed or issue_is_closed
    reasons = notes if notes is not None else {}
    relays: dict[int, str] = {}
    deliveries: dict[int, str] = {}
    seen: set[int] = set()
    lookups: dict[int, tuple[bool, float]] = {}
    while True:
        for issue in issues:
            if issue in relays:
                continue
            path = coord_dir / f"relay-{issue}.json"
            if path.exists():
                seen.add(issue)
                step = read_step(path)
                if step in TERMINAL_STEPS:
                    relays[issue] = step
            elif issue in seen:
                relays[issue] = "gone"
            else:
                if issue not in lookups:
                    lookups[issue] = (checker(repo, issue), clock())
                closed, started = lookups[issue]
                if closed:
                    relays[issue] = "gone"
                    reasons[issue] = "issue closed, no relay record"
                elif clock() - started >= no_relay_timeout:
                    relays[issue] = "gone"
                    reasons[issue] = f"no relay record after {no_relay_timeout:g}s"
        if since is not None and repo is not None:
            for issue in research_issues:
                if issue in deliveries:
                    continue
                comments = reader(repo, issue)
                if not isinstance(comments, list):
                    continue
                line = earliest_delivery(comments, since)
                if line is not None:
                    deliveries[issue] = line
        relays_done = len(relays) == len(issues)
        research_done = len(deliveries) == len(research_issues)
        if any_mode and (relays or deliveries):
            return relays, deliveries
        if not any_mode and relays_done and research_done:
            return relays, deliveries
        sleep(interval)


def wait_for(
    coord_dir: Path,
    issues: list[int],
    interval: float,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[int, str]:
    """Return the final state of each issue: merged, woken, or gone.

    A missing relay file counts as gone after it has been seen. A relay that
    never wrote its file is gone when GitHub reports its issue closed, or after
    the no-relay timeout while the issue is open (see poll_until).
    """
    relays, _deliveries = poll_until(coord_dir, issues, interval, sleep)
    return relays


def command_wait(
    issues: list[int],
    coord_dir: Path,
    interval: float,
    *,
    any_mode: bool = False,
    research: list[int] | None = None,
    since: str | None = None,
    no_relay_timeout: float = NO_RELAY_TIMEOUT,
) -> int:
    research_order = list(research or [])
    research_issues = list(dict.fromkeys(research_order))
    parsed: datetime | None = None
    repo: str | None = read_wait_repo(coord_dir)
    if research_issues:
        if since is None or not since.strip():
            print("missing: --since")
            return 1
        parsed = parse_since(since)
        if parsed is None:
            print("invalid: --since")
            return 1
        if repo is None:
            print("missing: dispatch.json repo")
            return 1
    unique = list(dict.fromkeys(issues))
    notes: dict[int, str] = {}
    relays, deliveries = poll_until(
        coord_dir,
        unique,
        interval,
        any_mode=any_mode,
        research=research_issues,
        since=parsed,
        repo=repo,
        no_relay_timeout=no_relay_timeout,
        notes=notes,
    )
    for issue in issues:
        if issue in relays:
            reason = f" ({notes[issue]})" if issue in notes else ""
            print(f"{issue}={relays[issue]}{reason}")
    for issue in research_order:
        if issue in deliveries:
            print(f"research #{issue}={deliveries[issue]}")
    if any(relays.get(issue) == "merged" for issue in issues):
        gate_command = [
            sys.executable,
            str(TICKET_GATE_SCRIPT),
            "--coord-dir",
            str(coord_dir),
        ]
        try:
            gate_res = subprocess.run(gate_command, capture_output=True, text=True)
        except OSError as exc:
            reason = first_output_line(str(exc), default="ticket-gate failed")
            print(f"gate-error: {reason}")
        else:
            if gate_res.returncode != 0:
                reason = first_output_line(
                    gate_res.stderr, gate_res.stdout, default="ticket-gate failed"
                )
                print(f"gate-error: {reason}")
            else:
                for line in gate_res.stdout.splitlines():
                    stripped = line.strip()
                    if any(stripped.startswith(p) for p in GATE_FORWARD_PREFIXES):
                        print(stripped)
    main_red = coord_dir / "main-red"
    if main_red.is_file():
        sys.stdout.write(main_red.read_text(encoding="utf-8"))
    deploy_red = coord_dir / "deploy-red"
    if deploy_red.is_file():
        sys.stdout.write(deploy_red.read_text(encoding="utf-8"))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)

    start = commands.add_parser("start", help="start one routine implement ticket")
    start.add_argument("--prefix", required=True, help="tab name prefix")
    start.add_argument("--issue", required=True, type=int, help="issue number")
    start.add_argument(
        "--skip-gate",
        default=None,
        metavar="REASON",
        help="dispatch even if ticket-gate fails; record reason in decisions.md",
    )
    start.add_argument(
        "--no-tests-first",
        default=None,
        metavar="REASON",
        help="redundant for low/normal risk (prints a note); refused for high risk",
    )
    start.add_argument(
        "--request",
        default=None,
        help="request id to link with requests.py after dispatch succeeds",
    )
    start.add_argument(
        "--fixes-main-red",
        action="store_true",
        help="write this issue into main-red fix_issue before creating the worktree",
    )
    start.add_argument(
        "--pin",
        action="append",
        default=None,
        metavar="ROLE=AGENT",
        help="pin a role to an agent; repeated and passed through to roles.py dispatch",
    )
    start.add_argument(
        "--pick",
        action="append",
        default=None,
        metavar="ROLE=AGENT[:LEVEL]",
        help="pick a role's agent from its roles.py choices; repeated and passed through to roles.py dispatch",
    )
    start.add_argument("--coord-dir", type=Path, default=None, help="coordination directory")

    fix_main_red = commands.add_parser(
        "fix-main-red", help="write the fix issue number into the main-red marker"
    )
    fix_main_red.add_argument("--issue", required=True, type=int, help="fix issue number")
    fix_main_red.add_argument(
        "--coord-dir", type=Path, default=None, help="coordination directory"
    )

    wait = commands.add_parser("wait", help="wait for relays or research deliveries")
    wait.add_argument(
        "--issue", type=int, nargs="+", default=None, help="relay issue numbers"
    )
    wait.add_argument(
        "--research",
        type=int,
        action="append",
        default=None,
        help="research issue to watch; may be repeated",
    )
    wait.add_argument(
        "--since",
        default=None,
        help="ISO 8601 dispatch time; required with --research",
    )
    wait.add_argument(
        "--any",
        action="store_true",
        dest="any_mode",
        help="return when any listed relay or research delivery arrives",
    )
    wait.add_argument("--coord-dir", type=Path, default=None, help="coordination directory")
    wait.add_argument(
        "--interval", type=float, default=30.0, help="polling interval in seconds"
    )
    wait.add_argument(
        "--no-relay-timeout",
        type=float,
        default=NO_RELAY_TIMEOUT,
        metavar="SECONDS",
        help="give up on a relay with no record after this long while its issue is open",
    )
    return parser


def main(arguments: list[str] | None = None) -> int:
    options = build_parser().parse_args(arguments)
    coord_dir = options.coord_dir if options.coord_dir is not None else default_coord_dir()
    if options.command == "start":
        return command_start(
            options.prefix,
            options.issue,
            coord_dir,
            request=options.request,
            fixes_main_red=options.fixes_main_red,
            skip_gate=options.skip_gate,
            pins=options.pin,
            picks=options.pick,
            no_tests_first=options.no_tests_first,
        )
    if options.command == "fix-main-red":
        return command_fix_main_red(options.issue, coord_dir)
    issues = list(options.issue or [])
    research = list(options.research or [])
    if not issues and not research:
        print("missing: --issue 或 --research")
        return 2
    return command_wait(
        issues,
        coord_dir,
        options.interval,
        any_mode=options.any_mode,
        research=research,
        since=options.since,
        no_relay_timeout=options.no_relay_timeout,
    )


if __name__ == "__main__":
    raise SystemExit(main())
