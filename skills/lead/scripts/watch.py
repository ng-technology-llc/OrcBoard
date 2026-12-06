#!/usr/bin/env python3
"""Lead watchdog: scan workers and relays for stagnation or errors (issue #529)."""
from __future__ import annotations

import argparse
from collections.abc import Sequence
import contextlib
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from typing import Any, Callable, Iterator

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
import _product  # noqa: E402
from orc.base import github, terminal  # noqa: E402
from orc.base.screen import screen_fingerprint  # noqa: E402
import boardcontract  # noqa: E402
import capacity  # noqa: E402
import coordfile  # noqa: E402
import relay as lead_relay  # noqa: E402

RELAY_STATE_PATTERN = re.compile(r"^relay-(\d+)\.json$")
ROLES_SCRIPT = SCRIPT_DIR / "roles.py"
CHECKQ_SCRIPT = SCRIPT_DIR / "checkq.py"
# Holds written by `roles.py relay-hold`: a held relay is neither reported nor restarted (issue #1021).
HOLDS_FILE_NAME = "holds.json"
# Machine overload, reported once for the whole machine (issue #1047).
# The 5-minute load average is used so one or two minutes of a spike do not wake a lead.
LOAD_LIMIT = 40.0
FREE_MEMORY_FLOOR_PCT = 15.0
# A new overload episode is reported only this long after the last report on this machine. An
# episode is the time from the first overloaded round until a round back under both limits; while
# it lasts, a suppressed overload is still the same episode, so it reports once 60 minutes have passed.
LOAD_ALERT_GAP_SECONDS = 60 * 60
LOAD_ALERT_KEEP = 50
LOAD_ALERT_FILE_NAME = "load-alert.json"
LOAD_ALERT_LOCK_NAME = "load-alert.lock"
LOAD_ALERT_ENV = "LEAD_LOAD_ALERT"
TOP_PROCESS_COUNT = 3
MEMORY_FREE_PATTERN = re.compile(r"System-wide memory free percentage:\s*([0-9.]+)%")
QUEUE_LINE_PATTERN = re.compile(r"running=(\d+)[^\n]*?cores=([0-9.]+)/")
# A stopped relay's GitHub facts are read at most this often, whatever the scan interval (issue #1021).
GITHUB_RECHECK_SECONDS = 5 * 60
# An issue comment whose first line starts with one of these is a conclusion or check line, not the lead's word.
WORKER_LINE_PREFIXES = ("DONE", "BLOCKED", "REVIEW", "CHECK", "PLAN")
SENTENCE_CHARS = 80
# A stopped relay is restarted automatically; more than AUTO_RESTART_LIMIT restarts inside
# AUTO_RESTART_WINDOW_SECONDS is reported as stuck instead (issue #815).
AUTO_RESTART_LIMIT = 2
AUTO_RESTART_WINDOW_SECONDS = 60 * 60
TOOL_TIMEOUT_SECONDS = 300
LOG_TAIL_CHARS = 120
# Contract lines already printed by this process (contract-warn / contract-unavailable).
_CONTRACT_LOG_SEEN: set[str] = set()
# Quick scan (issue #1022): wakes, merges and red markers are read every quick interval while the
# full scan keeps --interval. Merge-only exits immediately without batching.
QUICK_INTERVAL_SECONDS = 45.0
MERGE_BATCH_SECONDS = 0.0
RED_MARKER_NAMES = ("main-red", "deploy-red")
# A failed post-merge CI check writes `<branch>-ci-red` (main-ci-red for main), one per target (#1794).
CI_RED_SUFFIX = "-ci-red"
SEEN_KEYS = ("seen_wakes", "seen_merged", "seen_red")
EVENT_KINDS = frozenset({"wake_event", "merged_event", "red_event"})
WATCH_LOCK_NAME = "watch.lock"


def get_default_coord_dir() -> str:
    for candidate in (".claude/coord", ".scratch/coord"):
        if os.path.isdir(candidate):
            return candidate
    return ".scratch/coord"


def relay_woken_at(state: dict[str, Any]) -> datetime | None:
    """Last wake time of a relay that has stopped after waking the lead."""
    if str(state.get("step") or "").strip() != "woken":
        return None
    stage_times = state.get("stage_times")
    if not isinstance(stage_times, dict):
        return None
    wakes = stage_times.get("wakes")
    if not isinstance(wakes, list) or not wakes:
        return None
    last_wake = wakes[-1]
    if not isinstance(last_wake, dict):
        return None
    return parse_timestamp(last_wake.get("woken_at"))


def parse_timestamp(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc)
    if isinstance(value, str):
        val = value.strip()
        if not val:
            return None
        try:
            val = val.replace("Z", "+00:00")
            dt = datetime.fromisoformat(val)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except Exception:
            return None
    return None


def get_running_processes() -> list[tuple[int, str]]:
    try:
        res = subprocess.run(
            ["ps", "-ax", "-o", "pid=,command="],
            capture_output=True,
            text=True,
        )
        if res.returncode != 0:
            return []
        procs: list[tuple[int, str]] = []
        for line in res.stdout.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2:
                try:
                    p_id = int(parts[0])
                    procs.append((p_id, parts[1]))
                except ValueError:
                    continue
        return procs
    except Exception:
        return []


def is_relay_alive(
    issue_num: int,
    state_pid: int | None,
    running_procs: list[tuple[int, str]],
    prefix: str,
) -> bool:
    # Match by command line: the same issue number under another project's prefix is not this relay.
    issue_pat = re.compile(
        rf"(?:^|[\s/])relay\.py(?:\s.*)?(?:\s--issue(?:=|\s+){issue_num}(?:\s|$))"
    )
    prefix_pat = re.compile(rf"(?:^|\s)--prefix(?:=|\s+){re.escape(prefix)}(?:\s|$)")
    for _p_id, cmd in running_procs:
        if issue_pat.search(cmd) and prefix_pat.search(cmd):
            return True
    if isinstance(state_pid, int) and state_pid > 0:
        for p_id, cmd in running_procs:
            if p_id == state_pid and "relay.py" in cmd:
                return True
        if not running_procs:
            try:
                os.kill(state_pid, 0)
                return True
            except (OSError, PermissionError):
                pass
    return False


def get_herdr_agents() -> list[dict[str, Any]] | None:
    """Agents from `terminal.snapshot()`. None means herdr could not be read, which is not "no workers"."""
    try:
        snap = terminal.snapshot()
    except terminal.TerminalError:
        return None
    if not isinstance(snap, dict):
        return None
    agents = snap.get("agents")
    return agents if isinstance(agents, list) else None


_ORIG_GET_HERDR_AGENTS = get_herdr_agents


def _get_terminal_world() -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]]]:
    if get_herdr_agents is not _ORIG_GET_HERDR_AGENTS:
        return get_herdr_agents(), []
    try:
        snap = terminal.snapshot()
    except terminal.TerminalError:
        return None, []
    if not isinstance(snap, dict):
        return None, []
    agents = snap.get("agents")
    workspaces = snap.get("workspaces")
    return (
        agents if isinstance(agents, list) else None,
        workspaces if isinstance(workspaces, list) else [],
    )


def read_herdr_pane(pane_id: str) -> str:
    if not pane_id:
        return ""
    try:
        return terminal.read(pane_id, source="recent")
    except terminal.TerminalError:
        return ""


def extract_issue_num(prefix: str, name: str) -> int | None:
    m = re.match(rf"^{re.escape(prefix)}-[a-z]?([0-9]+)(?:[b-z])?$", name)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            return None
    return None


def load_watch_json(coord_dir: str) -> dict[str, Any]:
    watch_path = os.path.join(coord_dir, "watch.json")
    if not os.path.isfile(watch_path):
        return {}
    try:
        with open(watch_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_watch_json(coord_dir: str, data: dict[str, Any]) -> None:
    """Replace watch.json with data after checking it against the board contract.

    An error keeps the old file and prints one line; the watchdog goes on. A warning or an
    unavailable copy is written, and its line is printed once per process.
    """
    watch_path = os.path.join(coord_dir, "watch.json")
    report = boardcontract.check(os.path.basename(watch_path), data)
    if report.errors:
        sys.stderr.write("contract-error: " + "; ".join(report.errors) + "\n")
        return
    for line in coordfile.contract_lines(report):
        if line not in _CONTRACT_LOG_SEEN:
            _CONTRACT_LOG_SEEN.add(line)
            sys.stderr.write(line + "\n")
    tmp_path = f"{watch_path}.tmp.{os.getpid()}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(tmp_path, flags, 0o600)
    try:
        with open(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write("\n")
        os.replace(tmp_path, watch_path)
        os.chmod(watch_path, 0o600)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def is_already_reported(
    target: str, kind: str, prev_reported: dict[str, str]
) -> bool:
    if f"{target}::{kind}" in prev_reported or f"{target}:{kind}" in prev_reported:
        return True
    if target in prev_reported:
        prev_msg = str(prev_reported[target])
        if kind == "relay_stopped" and "relay 已停" in prev_msg:
            return True
        if kind == "unhandled_wake" and "叫醒" in prev_msg:
            return True
        if kind == "idle_no_relay" and "空闲" in prev_msg:
            return True
        if kind == "blocked_no_relay" and "卡在确认框" in prev_msg:
            return True
    return False


def load_relay_states(coord_dir: str) -> dict[int, dict[str, Any]]:
    """Every relay-<n>.json in the coordination directory, keyed by issue number."""
    relay_states: dict[int, dict[str, Any]] = {}
    if os.path.isdir(coord_dir):
        for name in os.listdir(coord_dir):
            m = RELAY_STATE_PATTERN.fullmatch(name)
            if m:
                iss_num = int(m.group(1))
                path = os.path.join(coord_dir, name)
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        relay_states[iss_num] = json.load(f)
                except Exception:
                    relay_states[iss_num] = {}
    return relay_states


def run_tool(argv: list[str], cwd: str | None = None) -> tuple[int, str, str]:
    """Run one command for a relay restart or a GitHub check. A failure to run is an exit code."""
    try:
        res = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            cwd=cwd,
            timeout=TOOL_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"
    except OSError as error:
        return 127, "", str(error)
    return res.returncode, res.stdout, res.stderr


def run_gh(args: Sequence[str], cwd: str | None = None) -> tuple[int, str, str]:
    """Run one `gh` command through `orc.base.github.call`, matching `run_tool`'s `(code, stdout, stderr)` return."""
    try:
        res = github.call(args, cwd=cwd, timeout=TOOL_TIMEOUT_SECONDS)
    except github.GitHubError as error:
        if error.kind == "timeout":
            return 124, "", "timed out"
        return 127, "", str(error)
    return res.returncode, res.stdout, res.stderr


def last_line(*texts: str) -> str:
    """The last non-empty line of the first text that has one."""
    for text in texts:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if lines:
            return lines[-1]
    return ""


def main_checkout(coord_dir: str) -> str | None:
    """The main checkout that holds the coordination directory, or None when git cannot say."""
    code, out, _ = run_tool(
        ["git", "-C", os.path.abspath(coord_dir), "rev-parse", "--show-toplevel"]
    )
    top = out.strip()
    return top if code == 0 and top else None


def github_repo(checkout: str) -> str | None:
    """`owner/name` of the checkout's origin on github.com; None when it is not one."""
    code, out, _ = run_tool(["git", "-C", checkout, "remote", "get-url", "origin"])
    remote = out.strip()
    match = re.search(r"github\.com[:/]([^/\s]+)/([^/\s]+?)(?:\.git)?/?$", remote)
    if code != 0 or match is None:
        return None
    return f"{match.group(1)}/{match.group(2)}"


def issue_state(checkout: str, issue: int) -> str | None:
    """`open` or `closed` for the issue on GitHub; None when GitHub or the remote cannot say."""
    repo = github_repo(checkout)
    if repo is None:
        return None
    code, out, _ = run_gh(
        ["api", f"repos/{repo}/issues/{issue}", "--jq", ".state"], cwd=checkout
    )
    state = out.strip()
    return state if code == 0 and state in {"open", "closed"} else None


def log_tail(path: Path) -> str:
    """The last non-empty line of a relay log, cut to LOG_TAIL_CHARS characters."""
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 4096))
            data = f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    lines = [line.strip() for line in data.splitlines() if line.strip()]
    return lines[-1][:LOG_TAIL_CHARS] if lines else ""


def recent_restarts(entries: Any, now: datetime) -> list[dict[str, Any]]:
    """The automatic restarts of one issue that happened inside the window."""
    if not isinstance(entries, list):
        return []
    kept: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        at = parse_timestamp(entry.get("at"))
        if at is not None and (now - at).total_seconds() <= AUTO_RESTART_WINDOW_SECONDS:
            kept.append(entry)
    return kept


def relay_pass(
    prefix: str,
    coord_dir: str,
    prev_watch: dict[str, Any],
    now: datetime,
    held: frozenset[int] = frozenset(),
) -> tuple[list[tuple[str, str, str]], dict[str, Any]]:
    """Restart a stopped relay (case a) once it has stopped in two rounds in a row and its issue is open.

    A relay whose step is `merged` or `woken` is never restarted here, and neither is an issue
    in `held` (a hold from `roles.py relay-hold`, issue #1021). An issue that GitHub
    reports closed is recorded once in `closed_issues` and never checked again. A relay that
    has already been restarted AUTO_RESTART_LIMIT times within the window, or whose restart
    fails, is reported as stuck.

    Returns the stuck candidates and the watch.json keys this pass owns: dead_seen,
    closed_issues and auto_restarts.
    """
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    prev_dead = prev_watch.get("dead_seen")
    if not isinstance(prev_dead, dict):
        prev_dead = {}
    closed = prev_watch.get("closed_issues")
    closed = dict(closed) if isinstance(closed, dict) else {}
    prev_history = prev_watch.get("auto_restarts")
    if not isinstance(prev_history, dict):
        prev_history = {}
    history: dict[str, list[dict[str, Any]]] = {}
    for key, entries in prev_history.items():
        kept = recent_restarts(entries, now)
        if kept:
            history[str(key)] = kept

    running_procs = get_running_processes()
    dead_now: list[int] = []
    for iss_num, st in sorted(load_relay_states(coord_dir).items()):
        step = str(st.get("step") or "").strip()
        if step in {"merged", "woken"} or iss_num in held:
            continue
        state_pid = st.get("pid")
        if not isinstance(state_pid, int):
            state_pid = None
        if is_relay_alive(iss_num, state_pid, running_procs, prefix):
            continue
        if str(iss_num) in closed:
            continue
        dead_now.append(iss_num)

    dead_seen: dict[str, str] = {}
    stuck: list[tuple[str, str, str]] = []
    checkout: str | None = None
    checkout_looked = False

    def stuck_item(iss_num: int, count: int, last_result: str) -> tuple[str, str, str]:
        tail = log_tail(Path(coord_dir) / f"relay-{iss_num}.log")
        message = (
            f"relay 已停，自动重启 {count} 次仍停"
            f"（最后一次：{last_result}；relay-{iss_num}.log 末行：{tail}）"
        )
        return (f"relay-{iss_num}", "relay_stopped", message)

    for iss_num in dead_now:
        key = str(iss_num)
        first_seen = prev_dead.get(key)
        if not isinstance(first_seen, str) or not first_seen:
            # First round this relay is seen stopped: wait for the next round.
            dead_seen[key] = now_iso
            continue
        dead_seen[key] = first_seen

        if not checkout_looked:
            checkout = main_checkout(coord_dir)
            checkout_looked = True
        if checkout is None:
            continue
        state = issue_state(checkout, iss_num)
        if state is None:
            # GitHub could not be read: no restart this round, checked again next round.
            continue
        if state == "closed":
            closed[key] = now_iso
            dead_seen.pop(key, None)
            continue

        recent = history.get(key, [])
        if len(recent) >= AUTO_RESTART_LIMIT:
            stuck.append(stuck_item(iss_num, len(recent), str(recent[-1].get("result") or "")))
            continue

        code, out, err = run_tool(
            [
                sys.executable,
                str(ROLES_SCRIPT),
                "relay-restart",
                "--prefix",
                prefix,
                "--issue",
                str(iss_num),
            ],
            cwd=checkout,
        )
        result = last_line(out, err) or f"exit {code}"
        attempts = [*recent, {"at": now_iso, "result": result}]
        history[key] = attempts
        # The next restart needs two more rounds of stopped state.
        dead_seen.pop(key, None)
        if code != 0 or result.startswith("failed:"):
            stuck.append(stuck_item(iss_num, len(attempts), result))

    state_out = {
        "dead_seen": dead_seen,
        "closed_issues": closed,
        "auto_restarts": history,
    }
    return stuck, state_out


def read_log_text(path: Path, size: int = 8192) -> str:
    """The last `size` bytes of a file as text; a missing or unreadable file reads as ""."""
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - size))
            return f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def wake_detail(log_path: Path, reason: str) -> str:
    """The detail the relay logged with its last wake of this reason, or "" when the log has none."""
    marker = f"WAKE EMITTED: wake: {reason}"
    for line in reversed(read_log_text(log_path).splitlines()):
        if marker in line:
            return line.split(marker, 1)[1].strip()
    return ""


def github_cache_fresh(at: Any, now: datetime) -> bool:
    moment = parse_timestamp(at)
    return moment is not None and 0 <= (now - moment).total_seconds() < GITHUB_RECHECK_SECONDS


def cached_entry(cache: dict[str, Any], key: str, now: datetime) -> dict[str, Any] | None:
    entry = cache.get(key)
    if isinstance(entry, dict) and github_cache_fresh(entry.get("at"), now):
        return entry
    return None


def prev_github_reads(prev_watch: dict[str, Any]) -> dict[str, Any]:
    reads = prev_watch.get("github_reads")
    return reads if isinstance(reads, dict) else {}


def github_target(coord_dir: str, here: dict[str, Any]) -> tuple[str, str] | None:
    """(main checkout, owner/name) when GitHub can be asked; looked up once per pass in `here`."""
    if "target" not in here:
        checkout = main_checkout(coord_dir)
        repo = github_repo(checkout) if checkout else None
        here["target"] = (checkout, repo) if checkout and repo else None
    return here["target"]


def parse_github_json(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def pr_number(state: dict[str, Any]) -> int | None:
    value = state.get("pr")
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value > 0:
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def judge_wake(
    state: dict[str, Any],
    comments: list[dict[str, Any]],
    pr_comments: list[dict[str, Any]],
    head: str,
    pr: int | None,
    woken_at: datetime,
) -> dict[str, Any]:
    """What the issue and its PR say since a wake (issue #1021).

    `lead` is true when an issue comment after the wake is not a conclusion or check line. The
    last conclusion comes from relay's conclusion_order, the same reading the relay uses (#1019).
    """
    lead = False
    blocked = ""
    for comment in comments:
        line = first_line(comment.get("body"))
        if line.startswith("BLOCKED"):
            blocked = line
        created = github.comment_time(comment.get("createdAt"))
        if created is not None and created > woken_at and line and not line.startswith(WORKER_LINE_PREFIXES):
            lead = True
    fail = ""
    for comment in pr_comments:
        line = first_line(comment.get("body"))
        if line.startswith("REVIEW FAIL"):
            fail = line
    inputs = lead_relay.conclusion_inputs(state, comments, pr_comments)
    order = lead_relay.conclusion_order(
        comments, pr_comments, head, inputs["failure_times"], inputs["handled_ids"]
    )
    done = order["latest_done"]
    done_sha = first_line(done.get("body")).split()[1][:8] if done else ""
    return {
        "lead": lead,
        "last_kind": order["last_kind"],
        "done_sha": done_sha,
        "pr": pr,
        "blocked": blocked[:SENTENCE_CHARS],
        "fail": fail[:SENTENCE_CHARS],
    }


def wake_github_facts(
    checkout: str,
    repo: str,
    issue: int,
    state: dict[str, Any],
    woken_at: datetime,
    prev_reads: dict[str, Any],
    now: datetime,
    reads_out: dict[str, Any],
) -> dict[str, Any] | None:
    """GitHub's answer for one stopped relay, read at most every GITHUB_RECHECK_SECONDS (issue #1021).

    At most two calls: the issue's comments, and the PR's comments and head. The entry goes to
    reads_out for watch.json. None means GitHub could not be read this time.
    """
    key = f"wake:{issue}"
    woken_iso = woken_at.strftime("%Y-%m-%dT%H:%M:%SZ")
    cached = cached_entry(prev_reads, key, now)
    if cached is not None and cached.get("woken_at") == woken_iso:
        reads_out[key] = cached
        return cached if cached.get("ok") is True else None
    entry: dict[str, Any] = {
        "at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "woken_at": woken_iso,
        "ok": False,
    }
    reads_out[key] = entry
    code, out, _ = run_gh(
        ["issue", "view", str(issue), "--repo", repo, "--json", "comments"], cwd=checkout
    )
    issue_data = parse_github_json(out) if code == 0 else None
    if issue_data is None:
        return None
    comments = [c for c in issue_data.get("comments") or [] if isinstance(c, dict)]
    pr = pr_number(state)
    head = ""
    pr_comments: list[dict[str, Any]] = []
    if pr is not None:
        code, out, _ = run_gh(
            ["pr", "view", str(pr), "--repo", repo, "--json", "comments,headRefOid"],
            cwd=checkout,
        )
        pr_data = parse_github_json(out) if code == 0 else None
        if pr_data is None:
            return None
        head = str(pr_data.get("headRefOid") or "")
        pr_comments = [c for c in pr_data.get("comments") or [] if isinstance(c, dict)]
    entry.update(judge_wake(state, comments, pr_comments, head, pr, woken_at), ok=True)
    return entry


def wake_sentence(reason: str, facts: dict[str, Any], detail: str) -> str:
    """The category sentence for a wake nobody has answered (issue #1021)."""
    if facts["last_kind"] == "done" and facts["done_sha"]:
        return f"可重启：最后一条是 DONE {facts['done_sha']}（= PR #{facts['pr']} 头）"
    if reason == "blocked" and facts["blocked"]:
        return f"BLOCKED 未答：{facts['blocked']}"
    if reason == "review-failed" and facts["fail"]:
        return f"REVIEW FAIL 未修：{facts['fail']}"
    return f"{reason} 未处理：{detail[:SENTENCE_CHARS] or '日志里没有叫醒详情'}"


def issue_closed(checkout: str, issue: int, prev_reads: dict[str, Any], now: datetime, reads_out: dict[str, Any]) -> bool:
    key = f"issue:{issue}"
    cached = cached_entry(prev_reads, key, now)
    if cached is not None:
        reads_out[key] = cached
        return cached.get("state") == "closed"
    entry = {"at": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "state": issue_state(checkout, issue)}
    reads_out[key] = entry
    return entry["state"] == "closed"


def load_holds(coord_dir: str) -> dict[str, dict[str, Any]]:
    """The holds in holds.json by issue number; a missing or malformed file holds nothing."""
    data = read_json_object(Path(coord_dir) / HOLDS_FILE_NAME)
    return {str(key): value for key, value in data.items() if isinstance(value, dict) and str(key).isdigit()}


def save_holds(coord_dir: str, holds: dict[str, Any]) -> None:
    path = Path(coord_dir) / HOLDS_FILE_NAME
    tmp_path = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(holds, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp_path, path)
    os.chmod(path, 0o600)


def hold_pass(
    coord_dir: str,
    now: datetime,
    prev_watch: dict[str, Any],
    reads_out: dict[str, Any],
) -> tuple[list[tuple[str, str, str]], frozenset[int], dict[str, Any] | None]:
    """Release the holds whose condition is met and return the issues still held (issue #1021).

    A hold releases when every issue in until_merged has landed (relay-<n>.json has merged_sha,
    or GitHub shows the issue closed), or when `until` has passed. A released hold is reported
    once as `hold_released` and removed from holds.json, which is returned in the third value.
    A hold with only a reason never releases.
    """
    holds = load_holds(coord_dir)
    if not holds:
        return [], frozenset(), None
    prev_reads = prev_github_reads(prev_watch)
    relay_states = load_relay_states(coord_dir)
    here: dict[str, Any] = {}

    def landed(issue: int) -> bool:
        if str((relay_states.get(issue) or {}).get("merged_sha") or "").strip():
            return True
        target = github_target(coord_dir, here)
        return target is not None and issue_closed(target[0], issue, prev_reads, now, reads_out)

    items: list[tuple[str, str, str]] = []
    held: set[int] = set()
    released = False
    for key in sorted(holds, key=int):
        hold = holds[key]
        number = int(key)
        reason = first_line(hold.get("reason")) or "没有原因"
        merged = [n for n in hold.get("until_merged") or [] if isinstance(n, int) and not isinstance(n, bool)]
        until = parse_timestamp(hold.get("until"))
        if (merged and all(landed(n) for n in merged)) or (until is not None and now >= until):
            items.append((f"relay-{number}", "hold_released", f"挂起条件已满足（{reason}），可重启"))
            del holds[key]
            released = True
        else:
            held.add(number)
    return items, frozenset(held), (holds if released else None)


def machine_load_averages() -> tuple[float, float] | None:
    """(1-minute, 5-minute) load average, or None when the system cannot say."""
    try:
        one, five, _fifteen = os.getloadavg()
    except OSError:
        return None
    return one, five


def parse_memory_pressure(text: str) -> float | None:
    """Free memory percentage from `memory_pressure -Q` (its last line reads `System-wide memory free percentage: N%`)."""
    match = MEMORY_FREE_PATTERN.search(text)
    return float(match.group(1)) if match else None


def parse_meminfo(text: str) -> float | None:
    """MemAvailable as a percentage of MemTotal, from /proc/meminfo text."""
    values: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        fields = rest.split()
        if key in ("MemTotal", "MemAvailable") and fields and fields[0].isdigit():
            values[key] = int(fields[0])
    total = values.get("MemTotal")
    available = values.get("MemAvailable")
    if not total or available is None:
        return None
    return round(available / total * 100, 1)


def free_memory_percent(system: str | None = None) -> float | None:
    """Free memory now as a percentage; None when the reading fails, so the memory limit is not judged."""
    if (system or sys.platform) == "darwin":
        code, out, _err = run_tool(["memory_pressure", "-Q"])
        return parse_memory_pressure(out) if code == 0 else None
    try:
        text = Path("/proc/meminfo").read_text(encoding="utf-8")
    except OSError:
        return None
    return parse_meminfo(text)


def top_processes(count: int = TOP_PROCESS_COUNT) -> list[str] | None:
    """The busiest processes by %CPU as `pid N X% name`; None when `ps` cannot be read."""
    code, out, _err = run_tool(["ps", "-Ao", "pid,pcpu,comm"])
    if code != 0:
        return None
    rows: list[tuple[float, str, str]] = []
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        try:
            cpu = float(parts[1])
        except ValueError:
            continue  # the header line
        rows.append((cpu, parts[0], os.path.basename(parts[2].strip())))
    rows.sort(key=lambda row: -row[0])
    return [f"pid {pid} {cpu:.1f}% {name}" for cpu, pid, name in rows[:count]]


def check_queue_load() -> tuple[int, float] | None:
    """How many checks the queue has admitted, and their estimated cores, from `checkq.py status`."""
    code, out, _err = run_tool([sys.executable, str(CHECKQ_SCRIPT), "status"])
    if code != 0:
        return None
    match = QUEUE_LINE_PATTERN.search(out)
    if not match:
        return None
    return int(match.group(1)), float(match.group(2))


def load_alert_message(
    load: tuple[float, float] | None,
    free_pct: float | None,
    queue: tuple[int, float] | None,
    top: list[str] | None,
) -> str:
    """One line for the lead to read to the Owner; each reading that could not be taken says 读不到."""

    def number(value: float | None) -> str:
        return "读不到" if value is None else f"{value:.1f}"

    one, five = load if load is not None else (None, None)
    queue_part = f"检查队列在跑 {queue[0]} 个、估计 {queue[1]:g} 核" if queue is not None else "检查队列读不到"
    top_part = "、".join(top) if top else "读不到"
    parts = [
        f"5 分钟平均负载 {number(five)}，1 分钟 {number(one)}",
        f"空闲内存 {'读不到' if free_pct is None else f'{free_pct:g}%'}",
        queue_part,
        f"最占 CPU：{top_part}",
    ]
    return "本机负载过高：" + "；".join(parts) + "。"


@contextlib.contextmanager
def load_alert_lock(path: Path) -> Iterator[None]:
    """Exclusive lock for the shared load-alert state, which every lead's watch on this machine writes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path.with_name(LOAD_ALERT_LOCK_NAME), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def save_load_alert(path: Path, state: dict[str, Any]) -> None:
    tmp_path = path.with_name(f"{path.name}.tmp.{os.getpid()}")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp_path, path)


def load_alert_enabled() -> bool:
    """LEAD_LOAD_ALERT=off turns the machine-load pass off; the test suite uses it so runs do not depend on the real load."""
    return os.environ.get(LOAD_ALERT_ENV, "").strip().lower() != "off"


def load_alert_pass(
    coord_dir: str,
    now: datetime,
    path: Path | None = None,
) -> list[tuple[str, str, str]]:
    """Report a machine overload once, however many leads' watches see it (issue #1047).

    Overloaded means the 5-minute load average is above LOAD_LIMIT, or free memory is below
    FREE_MEMORY_FLOOR_PCT. A reading that cannot be taken is not judged. The state file is shared
    by all watches on the machine, so the read, the decision and the write happen under one lock.
    """
    load = machine_load_averages()
    free_pct = free_memory_percent()
    over = (load is not None and load[1] > LOAD_LIMIT) or (free_pct is not None and free_pct < FREE_MEMORY_FLOOR_PCT)
    path = path or capacity.state_dir() / LOAD_ALERT_FILE_NAME
    items: list[tuple[str, str, str]] = []
    with load_alert_lock(path):
        state = read_json_object(path)
        before = json.dumps(state, sort_keys=True)
        if not over:
            if state.get("active"):
                state["active"] = False
                state["reported"] = False
        else:
            if not state.get("active"):
                state["active"] = True
                state["reported"] = False
            reports = [entry for entry in state.get("reports") or [] if isinstance(entry, dict)]
            last = parse_timestamp(reports[-1].get("at")) if reports else None
            gap_passed = last is None or (now - last).total_seconds() >= LOAD_ALERT_GAP_SECONDS
            if not state.get("reported") and gap_passed:
                message = load_alert_message(load, free_pct, check_queue_load(), top_processes())
                items.append(("machine-load", "machine-load", message))
                state["reported"] = True
                reports.append({
                    "at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "load1": None if load is None else round(load[0], 2),
                    "load5": None if load is None else round(load[1], 2),
                    "free_pct": free_pct,
                    "coord_dir": coord_dir,
                })
                state["reports"] = reports[-LOAD_ALERT_KEEP:]
        if json.dumps(state, sort_keys=True) != before:
            save_load_alert(path, state)
    return items


def unhandled_wake_candidates(
    prefix: str,
    coord_dir: str,
    now: datetime,
    relay_states: dict[int, dict[str, Any]],
    held: frozenset[int],
    working_issues: set[int],
    prev_reads: dict[str, Any],
    reads_out: dict[str, Any],
) -> list[tuple[str, str, str]]:
    """Case b: a relay's last wake nobody has answered for 10 minutes (issue #1021).

    Reported unless a reason to stay quiet exists: the issue is held, a worker of the issue is
    working, or the lead commented after the wake. GitHub's answer is cached for five minutes.
    """
    out: list[tuple[str, str, str]] = []
    here: dict[str, Any] = {}
    for iss_num in sorted(relay_states):
        st = relay_states[iss_num]
        if str(st.get("step") or "").strip() == "merged" or iss_num in held:
            continue
        stage_times = st.get("stage_times")
        wakes = stage_times.get("wakes") if isinstance(stage_times, dict) else None
        if not isinstance(wakes, list) or not wakes:
            continue
        last_wake = wakes[-1]
        if not isinstance(last_wake, dict) or last_wake.get("resumed_at"):
            continue
        reason = str(last_wake.get("reason") or "")
        if reason == "awaiting-approval":
            continue
        woken_at = parse_timestamp(last_wake.get("woken_at"))
        if woken_at is None:
            continue
        elapsed = (now - woken_at).total_seconds()
        if elapsed < 10 * 60 or iss_num in working_issues:
            continue
        facts = None
        target = github_target(coord_dir, here)
        if target is not None:
            facts = wake_github_facts(
                target[0], target[1], iss_num, st, woken_at, prev_reads, now, reads_out
            )
        if facts is not None and facts["lead"]:
            continue
        if facts is None:
            message = f"叫醒 {int(elapsed // 60)} 分钟没人处理"
        else:
            detail = wake_detail(Path(coord_dir) / f"relay-{iss_num}.log", reason)
            message = wake_sentence(reason, facts, detail)
        out.append((f"relay-{iss_num}", "unhandled_wake", message))
    return out


SYNC_DIR_NAME = ".ng-skill-sync"
# The background sync's latest origin/main commit must be covered by a finished full gate
# within this long, or the sync is reported as stalled (issue #983).
BACKGROUND_STALL_SECONDS = 2 * 60 * 60
FULL_GATE_FINISHED = {"passed", "failed", "timed_out"}
FULL_GATE_FAILED_RESULTS = {"failed", "timed_out"}
COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}")


def sync_dir() -> Path:
    return Path(os.path.expanduser("~")) / SYNC_DIR_NAME


def read_json_object(path: Path) -> dict[str, Any]:
    """The JSON object in path; a missing, unreadable or non-object file reads as {}."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def first_line(value: Any) -> str:
    for line in str(value or "").splitlines():
        if line.strip():
            return line.strip()
    return ""


def commit_in_repo(checkout: str, sha: str) -> bool:
    code, _out, _err = run_tool(["git", "-C", checkout, "cat-file", "-e", f"{sha}^{{commit}}"])
    return code == 0


def is_ancestor(checkout: str, older: str, newer: str) -> bool:
    code, _out, _err = run_tool(
        ["git", "-C", checkout, "merge-base", "--is-ancestor", older, newer]
    )
    return code == 0


def this_repo_in_sources(home: Path, checkout: str) -> bool:
    """True when a sources.json entry's local path is this main checkout; other projects are not ours."""
    sources = read_json_object(home / "sources.json").get("sources")
    if not isinstance(sources, dict):
        return False
    here = os.path.realpath(checkout)
    for entry in sources.values():
        local = entry.get("local") if isinstance(entry, dict) else None
        if isinstance(local, str) and local and os.path.realpath(local) == here:
            return True
    return False


def _is_orcboard_checkout(checkout: str) -> bool:
    return (Path(checkout) / "orc" / "entry" / "skills.py").is_file()


def is_self_installed_lead(user_home: Path | None = None, checkout: str | None = None) -> bool:
    """True when a self-installed orcboard lead marker matches `checkout` (or any root when `checkout` is None)."""
    for root in _product.installed_skill_roots(home=user_home):
        marker = root / "lead" / ".ng-managed.json"
        if not marker.is_file():
            continue
        data = read_json_object(marker)
        if data.get("managed_by") != "orcboard":
            continue
        if checkout is None or _is_orcboard_checkout(checkout):
            return True
        commit = str(data.get("project_commit") or "").strip()
        if COMMIT_PATTERN.fullmatch(commit) and commit_in_repo(checkout, commit):
            return True
    return False


def background_pass(
    coord_dir: str, now: datetime, home: Path | None = None
) -> list[tuple[str, str, str]]:
    """Wake the lead about this repository's background skill sync (issue #983).

    Four alerts, each keyed by its commit: a full gate failed or timed out on an origin/main
    commit (`failed`), a full gate that did not start (`not_started`), a timed check that failed
    on origin/main (`timed_check_failed`), and a sync that stalled (`stalled`): the latest
    origin/main commit is older than BACKGROUND_STALL_SECONDS and no full gate has finished on
    it or on a newer commit. It reads ~/.ng-skill-sync only, never writes there, and never
    fetches. A missing or malformed file, or a commit this repository does not have, raises nothing.
    """
    user_home = home.parent if (home is not None and home.name == SYNC_DIR_NAME) else None
    home = home or sync_dir()
    checkout = main_checkout(coord_dir)
    if checkout is None or not this_repo_in_sources(home, checkout):
        return []
    if is_self_installed_lead(user_home=user_home, checkout=checkout):
        return []
    code, out, _ = run_tool(
        ["git", "-C", checkout, "rev-parse", "--verify", "--quiet", "origin/main^{commit}"]
    )
    origin_main = out.strip()
    if code != 0 or not COMMIT_PATTERN.fullmatch(origin_main):
        return []

    items: list[tuple[str, str, str]] = []
    full = read_json_object(home / "full-gate.json")
    records = [rec for rec in (full.get("current"), full.get("previous")) if isinstance(rec, dict)]
    seen: set[tuple[str, str]] = set()
    for rec in records:
        sha = str(rec.get("commit") or "")
        state = str(rec.get("state") or "")
        if state in {"", "running"} or not COMMIT_PATTERN.fullmatch(sha):
            continue
        if not commit_in_repo(checkout, sha):
            continue
        layers_raw = rec.get("layers")
        layers = [layer for layer in layers_raw if isinstance(layer, dict)] if isinstance(layers_raw, list) else []
        layer_failed = any(str(layer.get("result") or "") in FULL_GATE_FAILED_RESULTS for layer in layers)
        if state == "interrupted" or (state == "failed" and not layers):
            kind, label = "not_started", "后台全量没跑起来"
        elif state in FULL_GATE_FAILED_RESULTS or layer_failed:
            kind, label = "failed", "后台全量失败"
        else:
            continue
        if (sha, kind) in seen:
            continue
        seen.add((sha, kind))
        reason = first_line(rec.get("reason")) or "没有原因"
        log_path = str(rec.get("log") or "") or "未记录"
        items.append((
            f"full-gate:{sha}",
            kind,
            f"{label}：提交 {sha[:8]}，{reason}（日志 {log_path}）",
        ))

    finished = next((rec for rec in records if str(rec.get("state") or "") in FULL_GATE_FINISHED), None)
    covered = any(
        str(rec.get("commit") or "") == origin_main
        and str(rec.get("state") or "") in FULL_GATE_FINISHED | {"running"}
        for rec in records
    )
    if finished is not None and not covered:
        finished_sha = str(finished.get("commit") or "")
        if (
            COMMIT_PATTERN.fullmatch(finished_sha)
            and commit_in_repo(checkout, finished_sha)
            and not is_ancestor(checkout, origin_main, finished_sha)
        ):
            ts_code, ts_out, _ = run_tool(
                ["git", "-C", checkout, "log", "-1", "--format=%ct", origin_main]
            )
            try:
                committed_at = int(ts_out.strip())
            except ValueError:
                committed_at = None
            if ts_code == 0 and committed_at is not None:
                age = now.timestamp() - committed_at
                if age > BACKGROUND_STALL_SECONDS:
                    items.append((
                        f"background-stall:{origin_main}",
                        "stalled",
                        f"后台同步停住：全量停在 {finished_sha[:8]}，main 最新提交 {origin_main[:8]} "
                        f"已 {age / 3600:.1f} 小时没有全量检查（看 python3 tools/sync_sources.py --status 和日志）",
                    ))

    verified = read_json_object(home / "verified.json")
    verified_sha = str(verified.get("commit") or "")
    verified_failed = str(verified.get("result") or "") == "failed" or verified.get("timed_out") is True
    if (
        verified_failed
        and COMMIT_PATTERN.fullmatch(verified_sha)
        and commit_in_repo(checkout, verified_sha)
        and is_ancestor(checkout, verified_sha, origin_main)
    ):
        tail = last_line(str(verified.get("output_tail") or "")) or "没有输出"
        items.append((
            f"timed-check:{verified_sha}",
            "timed_check_failed",
            f"后台定时检查失败，同步停住：提交 {verified_sha[:8]}，{tail}"
            "（看 python3 tools/sync_sources.py --status）",
        ))
    return items


def project_gate_pass(coord_dir: str, home: Path | None = None) -> list[tuple[str, str, str]]:
    """Wake the lead when a project skill failed its on-machine smoke check (issue #1034).

    Reads ~/.ng-skill-sync/project-gates.json only. For each source whose local path (with ~
    expanded and the real path resolved) is this main checkout, its `failed` record, the most
    recent smoke failure, is reported once per commit as `project-gate:<sha>`. It never writes
    there and never fetches. A missing or malformed file, a source that is not this checkout,
    or a commit this repository does not have raises nothing.
    """
    user_home = home.parent if (home is not None and home.name == SYNC_DIR_NAME) else None
    home = home or sync_dir()
    checkout = main_checkout(coord_dir)
    if checkout is None:
        return []
    if is_self_installed_lead(user_home=user_home, checkout=checkout):
        return []
    sources = read_json_object(home / "project-gates.json").get("sources")
    if not isinstance(sources, dict):
        return []
    here = os.path.realpath(checkout)

    items: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for entry in sources.values():
        if not isinstance(entry, dict):
            continue
        local = entry.get("local")
        if not isinstance(local, str) or not local:
            continue
        if os.path.realpath(os.path.expanduser(local)) != here:
            continue
        failed = entry.get("failed")
        if not isinstance(failed, dict):
            continue
        sha = str(failed.get("commit") or "")
        if not COMMIT_PATTERN.fullmatch(sha) or sha in seen or not commit_in_repo(checkout, sha):
            continue
        seen.add(sha)
        reason = first_line(failed.get("reason")) or "没有原因"
        log_path = str(failed.get("log") or "") or "未记录"
        delivered = str(entry.get("delivered_commit") or "")
        if COMMIT_PATTERN.fullmatch(delivered):
            tail = f"没有送出，仍是 {delivered[:8]}（日志 {log_path}）"
        else:
            tail = f"没有送出（日志 {log_path}），这台机器还没送过新来源的版本"
        items.append((
            f"project-gate:{sha}",
            "smoke_failed",
            f"领队技能上机冒烟没过：提交 {sha[:8]}，{reason}，{tail}",
        ))
    return items


# #1584: cleanup leaves finished worktrees unsure; more than this many wakes the lead.
UNSURE_PILE_THRESHOLD = 10
UNSURE_SUMMARY_FILE_NAME = "unsure-summary.json"


def unsure_pile_pass(coord_dir: str) -> list[tuple[str, str, str]]:
    """Wake the lead when cleanup left more than ten finished worktrees unsure (issue #1584).

    Reads <coord-dir>/unsure-summary.json only; cleanup.py writes it at the end of each run. The
    report key carries a digest of the directory names, so an unchanged list is reported once and
    a new directory reports again. A missing or malformed file raises nothing and reports nothing.
    It never runs cleanup or audit itself.
    """
    summary = read_json_object(Path(coord_dir) / UNSURE_SUMMARY_FILE_NAME)
    count = summary.get("count")
    dirs = summary.get("dirs")
    if isinstance(count, bool) or not isinstance(count, int) or count <= UNSURE_PILE_THRESHOLD:
        return []
    if not isinstance(dirs, list):
        return []
    names = sorted(str(name) for name in dirs)
    digest = hashlib.sha256("\0".join(names).encode("utf-8")).hexdigest()[:12]
    line = first_line(summary.get("line")) or f"unsure-summary: 已关单 {count} 个"
    return [(f"unsure-pile:{digest}", "unsure_pile", line)]


def scan_once(
    prefix: str,
    coord_dir: str,
    prev_watch: dict[str, Any],
    now: datetime,
    held: frozenset[int] = frozenset(),
    github_reads: dict[str, Any] | None = None,
) -> tuple[list[tuple[str, str, str]], dict[str, Any], dict[str, Any]]:
    """Scan relays and workers once.

    `held` issues are not reported. `github_reads`, when given, receives the GitHub answers this
    pass used, for watch.json.

    Returns:
    - stuck_candidates: list of (target_name, kind, message)
    - updated_reported: dict of {f"{target}::{kind}": message} (pruned of resolved causes)
    - updated_workers: dict of {worker_name: {last_changed_at, screen_hash}}
    """
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    prev_reported: dict[str, str] = prev_watch.get("reported", {})
    if not isinstance(prev_reported, dict):
        prev_reported = {}
    prev_workers: dict[str, Any] = prev_watch.get("workers", {})
    if not isinstance(prev_workers, dict):
        prev_workers = {}

    running_procs = get_running_processes()
    workspace_id = (terminal.current_place() or "").strip()

    # Herdr/hc workers are read first: a wake is not reported while a worker of its issue is working.
    agents, workspaces = _get_terminal_world()
    allowed_workspaces = (
        terminal.matching_places(workspace_id, workspaces=workspaces) if workspace_id else set()
    )
    workers: list[dict[str, Any]] = []
    prefix_tag = f"{prefix}-"
    for ag in agents or []:
        name = str(ag.get("name") or ag.get("label") or "").strip()
        if not name.startswith(prefix_tag):
            continue
        if workspace_id:
            ag_ws = str(ag.get("workspace_id") or "").strip()
            pane = str(ag.get("pane_id") or "").strip()
            tab = str(ag.get("tab_id") or "").strip()
            if (
                ag_ws not in allowed_workspaces
                and not pane.startswith(f"{workspace_id}:")
                and not tab.startswith(f"{workspace_id}:")
            ):
                continue
        workers.append(ag)

    workers.sort(key=lambda w: str(w.get("name") or ""))
    working_issues = {
        num
        for num in (
            extract_issue_num(prefix, str(w.get("name") or "").strip())
            for w in workers
            if str(w.get("agent_status") or w.get("status") or "").strip().lower() == "working"
        )
        if num is not None
    }

    # 1. Case b for relays (unhandled wakes). Case a (a stopped relay) is handled by relay_pass.
    relay_states = load_relay_states(coord_dir)
    stuck_candidates: list[tuple[str, str, str]] = unhandled_wake_candidates(
        prefix,
        coord_dir,
        now,
        relay_states,
        held,
        working_issues,
        prev_github_reads(prev_watch),
        github_reads if github_reads is not None else {},
    )
    new_workers_state: dict[str, Any] = {}

    if agents is None:
        # herdr could not be read: no worker is checked this round, and worker timers and
        # reports are kept as they were, because their causes have not gone away.
        new_workers_state = dict(prev_workers)
        stuck_candidates.append(("watch", "herdr_unavailable", "herdr 调不通，本轮没查工人"))

    for w in workers:
        name = str(w.get("name") or "").strip()
        pane_id = str(w.get("pane_id") or "").strip()
        status = str(w.get("agent_status") or w.get("status") or "").strip().lower()

        pane_text = read_herdr_pane(pane_id) if pane_id else ""
        content_hash = screen_fingerprint(pane_text)

        prev_w = prev_workers.get(name)
        if isinstance(prev_w, dict):
            prev_hash = prev_w.get("screen_hash")
            prev_last_changed = prev_w.get("last_changed_at")
        elif isinstance(prev_w, str):
            prev_hash = None
            prev_last_changed = prev_w
        else:
            prev_hash = None
            prev_last_changed = None

        if prev_last_changed:
            if prev_hash is None or content_hash == prev_hash:
                last_changed_at = prev_last_changed
            else:
                last_changed_at = now_iso
        else:
            last_changed_at = now_iso

        iss_num = extract_issue_num(prefix, name)
        woken_at = None
        if iss_num is not None and iss_num in relay_states:
            woken_at = relay_woken_at(relay_states[iss_num])
        worker_unseen = name not in prev_workers
        # No watch record after a wake is not evidence the screen changed.
        if worker_unseen and woken_at is not None and status in {"idle", "done"}:
            last_changed_at = woken_at.astimezone(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )

        new_workers_state[name] = {
            "last_changed_at": last_changed_at,
            "screen_hash": content_hash,
        }

        # c. 工人 idle、done 或 blocked，屏幕连续 10 分钟没变，且它的单号没有活着的 relay。
        # idle/done → stuck: <名字> 空闲 <N> 分钟，没有 relay 管；blocked（卡在确认框）→ stuck: <名字> 卡在确认框 <N> 分钟，没有 relay 管。
        # idle/done 且名字对不上任何 relay-<n>.json（--tag 起的调研、规划、样稿等一次性工人）是正常完工，不报。
        # step=woken 且工人不在记录里，或 last_changed_at 不晚于最后一次 woken_at：idle/done 不报。blocked 照常报。
        if status in {"idle", "done", "blocked"} and iss_num not in held:
            lc_dt = parse_timestamp(last_changed_at)
            if lc_dt is not None:
                unchanged_sec = (now - lc_dt).total_seconds()
                if unchanged_sec >= 10 * 60:
                    has_living_relay = False
                    if iss_num is not None and iss_num in relay_states:
                        relay_state = relay_states[iss_num]
                        relay_step = str(relay_state.get("step") or "").strip()
                        state_pid = relay_state.get("pid")
                        if not isinstance(state_pid, int):
                            state_pid = None
                        if relay_step != "merged" and is_relay_alive(
                            iss_num, state_pid, running_procs, prefix
                        ):
                            has_living_relay = True
                    # iss_num is None or absent from relay_states means the name matches no relay file.
                    relay_known = iss_num is not None and iss_num in relay_states
                    quiet_since_wake = False
                    if status != "blocked" and woken_at is not None:
                        if worker_unseen:
                            quiet_since_wake = True
                        else:
                            quiet_since_wake = lc_dt <= woken_at
                    if not quiet_since_wake and not has_living_relay and (
                        status == "blocked" or relay_known
                    ):
                        n_min = int(unchanged_sec // 60)
                        if status == "blocked":
                            stuck_candidates.append(
                                (
                                    name,
                                    "blocked_no_relay",
                                    f"卡在确认框 {n_min} 分钟，没有 relay 管",
                                )
                            )
                        else:
                            stuck_candidates.append(
                                (
                                    name,
                                    "idle_no_relay",
                                    f"空闲 {n_min} 分钟，没有 relay 管",
                                )
                            )

    # Maintain reported state:
    # Retain previously reported items whose cause is still present.
    # Prune previously reported items whose cause has disappeared.
    updated_reported: dict[str, str] = {}
    for target, kind, message in stuck_candidates:
        if is_already_reported(target, kind, prev_reported):
            updated_reported[f"{target}::{kind}"] = message
    if agents is None:
        # Worker causes were not looked at this round; keep their reports so they are not repeated.
        for key, message in prev_reported.items():
            target = str(key).split("::")[0]
            if target != "watch" and not target.startswith("relay-"):
                updated_reported[str(key)] = str(message)

    return stuck_candidates, updated_reported, new_workers_state


def dict_value(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def last_wake_record(state: dict[str, Any]) -> dict[str, Any] | None:
    """The newest entry of stage_times.wakes, or None when the relay has never woken the lead."""
    stage_times = state.get("stage_times")
    wakes = stage_times.get("wakes") if isinstance(stage_times, dict) else None
    if not isinstance(wakes, list) or not wakes or not isinstance(wakes[-1], dict):
        return None
    return wakes[-1]


def read_red_marker(coord: Path, name: str) -> tuple[str, str] | None:
    """(mark, summary) of a red marker that exists, else None.

    The mark changes when the marker's last_sha changes. The summary is `<sha 前 9 位> <failure 首行>`
    for the JSON the relay writes; any other content gives its first line.
    """
    try:
        text = (coord / name).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        sha = str(data.get("last_sha") or data.get("sha") or "").strip()
        summary = f"{sha[:9]} {first_line(data.get('failure'))}".strip()
        mark = sha or hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        return mark, summary
    head = first_line(text)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16], head


def red_marker_names(coord: Path) -> list[str]:
    """Every red marker to read: main-red, deploy-red, and each `<branch>-ci-red` in the coord dir (#1794)."""
    try:
        ci_names = sorted(
            entry.name
            for entry in coord.iterdir()
            if entry.name.endswith(CI_RED_SUFFIX) and entry.is_file()
        )
    except OSError:
        ci_names = []
    return [*RED_MARKER_NAMES, *ci_names]


def red_wake_text(name: str, summary: str) -> str:
    """The wake line of a red marker. A CI marker of a branch other than main says which branch is red (#1794)."""
    if name.endswith(CI_RED_SUFFIX) and name != "main-ci-red":
        summary = f"{name[: -len(CI_RED_SUFFIX)]} 红 {summary}"
    return f"wake: {name} {summary}".rstrip()


def seen_pass(
    coord_dir: str,
    held: frozenset[int],
    prev_watch: dict[str, Any],
) -> tuple[list[tuple[str, str, str]], dict[str, Any]]:
    """Quick scan (issue #1022): the wakes, merges and red markers that are new since the last scan.

    A watch.json without seen_* is a first scan: what is there now is recorded and nothing is
    reported. An event of a held issue is recorded but not reported. A red marker that is gone is
    forgotten, so one that comes back counts as new. Returns the event lines (kinds in EVENT_KINDS)
    and the seen_* values to keep in watch.json.
    """
    baseline = not all(key in prev_watch for key in SEEN_KEYS)
    prev_wakes = dict_value(prev_watch.get("seen_wakes"))
    prev_merged = dict_value(prev_watch.get("seen_merged"))
    prev_red = dict_value(prev_watch.get("seen_red"))
    wakes: dict[str, Any] = dict(prev_wakes)
    merged: dict[str, Any] = dict(prev_merged)
    red: dict[str, Any] = {}
    items: list[tuple[str, str, str]] = []
    coord = Path(coord_dir)

    for iss_num, st in sorted(load_relay_states(coord_dir).items()):
        key = str(iss_num)
        is_held = iss_num in held
        last = last_wake_record(st)
        woken_at = last.get("woken_at") if last else None
        if isinstance(woken_at, str) and woken_at:
            wakes[key] = woken_at
            if not baseline and prev_wakes.get(key) != woken_at and not is_held:
                reason = str(last.get("reason") or "")
                detail = wake_detail(coord / f"relay-{iss_num}.log", reason)
                line = f"wake: #{iss_num} {reason} {detail}".rstrip()
                items.append((f"relay-{iss_num}", "wake_event", line))
        if str(st.get("step") or "").strip() == "merged":
            # merged_sha is written before the post-merge check runs, so only the step counts.
            sha = str(st.get("merged_sha") or "").strip()
            mark = sha or "merged"
            merged[key] = mark
            if not baseline and prev_merged.get(key) != mark and not is_held:
                items.append((f"relay-{iss_num}", "merged_event", f"merged: #{iss_num} {sha[:9]}".rstrip()))

    for name in red_marker_names(coord):
        found = read_red_marker(coord, name)
        if found is None:
            continue
        mark, summary = found
        red[name] = mark
        if not baseline and prev_red.get(name) != mark:
            items.append((name, "red_event", red_wake_text(name, summary)))

    return items, {"seen_wakes": wakes, "seen_merged": merged, "seen_red": red}


def persist_seen(coord_dir: str, now: datetime, prev_watch: dict[str, Any], state: dict[str, Any]) -> None:
    """Write the seen_* values when they changed; a round with no new event writes nothing."""
    if all(prev_watch.get(key) == value for key, value in state.items()):
        return
    save_watch_json(coord_dir, {
        **prev_watch,
        "updated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        **state,
    })


def scan_seen(coord_dir: str, held: frozenset[int]) -> list[tuple[str, str, str]]:
    """One quick scan on its own, for the merge batch: reads watch.json, records what it saw."""
    now = datetime.now(timezone.utc)
    prev_watch = load_watch_json(coord_dir)
    items, state = seen_pass(coord_dir, held, prev_watch)
    persist_seen(coord_dir, now, prev_watch, state)
    return items


def wait_for_merge_batch(
    first: list[tuple[str, str, str]],
    scan: Callable[[], list[tuple[str, str, str]]],
    *,
    step: float,
    window: float = MERGE_BATCH_SECONDS,
    sleep: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
) -> list[tuple[str, str, str]]:
    """Merges only: keep scanning for `window` seconds so one exit carries the batch (issue #1022).

    Any other event ends the wait at once. `sleep` and `clock` are injected by the tests.
    """
    if window <= 0:
        return list(first)
    sleep_fn = sleep or time.sleep
    clock_fn = clock or time.monotonic
    events = list(first)
    deadline = clock_fn() + window
    while clock_fn() < deadline:
        sleep_fn(min(step, max(deadline - clock_fn(), 0.0)))
        more = scan()
        events.extend(more)
        if any(kind != "merged_event" for _target, kind, _message in more):
            break
    return events


def watch_lock_path(coord_dir: str) -> Path:
    return Path(coord_dir) / WATCH_LOCK_NAME


def claim_watch(coord_dir: str, pid: int | None = None) -> None:
    """Record `pid` (default: this process) as the one watch.py of the coordination directory.

    The flock is held only while the pid is written, so a newer watch.py takes over at once. The
    older one finds another pid before its next quick scan and exits (issue #1022).
    """
    lock_path = watch_lock_path(coord_dir)
    payload = f"{os.getpid() if pid is None else pid}\n".encode("ascii")
    for _ in range(10):
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                st_fd = os.fstat(fd)
                try:
                    st_path = os.stat(lock_path)
                except FileNotFoundError:
                    continue
                if (st_fd.st_dev, st_fd.st_ino) != (st_path.st_dev, st_path.st_ino):
                    continue
                os.ftruncate(fd, 0)
                os.write(fd, payload)
                return
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def release_watch(coord_dir: str, pid: int | None = None) -> None:
    """Remove watch.lock only when it still records `pid` (default: this process) under flock."""
    lock_path = watch_lock_path(coord_dir)
    target_pid = os.getpid() if pid is None else pid
    try:
        fd = os.open(lock_path, os.O_RDONLY)
    except OSError:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            st_fd = os.fstat(fd)
            st_path = os.stat(lock_path)
            if (st_fd.st_dev, st_fd.st_ino) != (st_path.st_dev, st_path.st_ino):
                return
            text = os.read(fd, 128).decode("utf-8", errors="replace").strip()
            if text.isdigit() and int(text) == target_pid:
                os.unlink(lock_path)
        except OSError:
            pass
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def watch_owner(coord_dir: str) -> int | None:
    """The pid recorded by the last claim, or None when the lock file is missing or unreadable."""
    try:
        with open(watch_lock_path(coord_dir), "rb") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_SH)
            text = f.read().decode("utf-8", errors="replace").strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


def orphan_reason(check_parent: bool = True) -> str:
    """Why this watch.py must not run here, or "" (issue #1022, the rule lead-wait.py uses).

    A watch.py whose standard output is /dev/null, or that the shell which started it has left
    (a `&` launch), would swallow its wake lines, so it refuses to start.
    """
    try:
        out = os.fstat(1)
        null = os.stat(os.devnull)
        if (out.st_ino, out.st_dev) == (null.st_ino, null.st_dev):
            return "标准输出是 /dev/null"
    except OSError:
        pass
    if check_parent:
        time.sleep(2)  # 让带 & 启动时外层 shell 先退出，脱离才看得出来
        if os.getppid() == 1:
            return "进程已脱离调用它的 shell"
    return ""


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Watchdog for stalled workers and dead relays"
    )
    parser.add_argument("--prefix", required=True, help="Worker prefix (e.g. ab)")
    parser.add_argument(
        "--coord-dir",
        default=None,
        help="Coordination directory; defaults to active coord dir",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=300.0,
        help="Scan interval in seconds (default: 300)",
    )
    parser.add_argument(
        "--quick-interval",
        type=float,
        default=QUICK_INTERVAL_SECONDS,
        help="Seconds between quick scans of relays and red markers (default: 45)",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single scan iteration and exit",
    )
    args = parser.parse_args()

    coord_dir = args.coord_dir or get_default_coord_dir()
    interval = args.interval
    quick_interval = args.quick_interval if args.quick_interval > 0 else QUICK_INTERVAL_SECONDS
    # --once and interval 0 are one-off checks: they neither claim the directory nor wait.
    loop_mode = not args.once and interval > 0
    if loop_mode:
        why = orphan_reason(check_parent=True)
        if why:
            sys.stderr.write(f"{why}：watch.py 只能用后台任务起（不加 &、不重定向输出）\n")
            return 2
        claim_watch(coord_dir)

    held: frozenset[int] = frozenset()
    next_full = 0.0
    try:
        while True:
            if loop_mode:
                owner = watch_owner(coord_dir)
                if owner is not None and owner != os.getpid():
                    print(f"watch: replaced by {owner}", flush=True)
                    return 0

            now = datetime.now(timezone.utc)
            prev_watch = load_watch_json(coord_dir)
            full = args.once or time.monotonic() >= next_full
            new_items: list[tuple[str, str, str]] = []

            if full:
                github_reads: dict[str, Any] = {}
                hold_items, held, changed_holds = hold_pass(coord_dir, now, prev_watch, github_reads)
                if changed_holds is not None:
                    save_holds(coord_dir, changed_holds)

            event_items, seen_state = seen_pass(coord_dir, held, prev_watch)

            if full:
                stuck_items, updated_reported, new_workers = scan_once(
                    prefix=args.prefix,
                    coord_dir=coord_dir,
                    prev_watch=prev_watch,
                    now=now,
                    held=held,
                    github_reads=github_reads,
                )
                relay_items, relay_keys = relay_pass(
                    prefix=args.prefix,
                    coord_dir=coord_dir,
                    prev_watch=prev_watch,
                    now=now,
                    held=held,
                )
                background_items = background_pass(coord_dir, now)
                gate_items = project_gate_pass(coord_dir)
                unsure_items = unsure_pile_pass(coord_dir)
                try:
                    load_items = load_alert_pass(coord_dir, now) if load_alert_enabled() else []
                except OSError:
                    # An unwritable state directory must not stop the watchdog; the overload is then not registered.
                    load_items = []
                stuck_items = [*stuck_items, *relay_items, *background_items, *gate_items, *unsure_items, *load_items, *hold_items]

                prev_reported = prev_watch.get("reported", {})
                if not isinstance(prev_reported, dict):
                    prev_reported = {}
                # A relay still stopped, or a background, project-gate or unsure-pile cause still present, keeps its report.
                for target, kind, message in [*relay_items, *background_items, *gate_items, *unsure_items]:
                    if is_already_reported(target, kind, prev_reported):
                        updated_reported[f"{target}::{kind}"] = message

                # Every stuck item that has not already been reported in this round
                new_items = [
                    (target, kind, message)
                    for target, kind, message in stuck_items
                    if not is_already_reported(target, kind, prev_reported)
                ]
                for target, kind, message in new_items:
                    updated_reported[f"{target}::{kind}"] = message
                # A wake that this round already prints as unhandled (case b) is one line, not two.
                unhandled = {target for target, kind, _message in new_items if kind == "unhandled_wake"}
                event_items = [
                    item for item in event_items if not (item[1] == "wake_event" and item[0] in unhandled)
                ]

                save_watch_json(coord_dir, {
                    "updated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "reported": updated_reported,
                    "workers": new_workers,
                    **relay_keys,
                    **seen_state,
                    "github_reads": github_reads,
                })
                next_full = time.monotonic() + interval
            else:
                persist_seen(coord_dir, now, prev_watch, seen_state)

            lines = [*new_items, *event_items]
            if lines:
                if loop_mode and not new_items and all(kind == "merged_event" for _target, kind, _message in lines):
                    lines = wait_for_merge_batch(lines, lambda: scan_seen(coord_dir, held), step=quick_interval)
                for target, kind, message in lines:
                    print(message if kind in EVENT_KINDS else f"stuck: {target} {message}", flush=True)
                return 0

            if args.once or interval <= 0:
                return 0

            time.sleep(quick_interval)
    finally:
        if loop_mode:
            release_watch(coord_dir)


if __name__ == "__main__":
    sys.exit(main())
