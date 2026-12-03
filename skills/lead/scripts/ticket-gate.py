#!/usr/bin/env python3
"""Check ticket overlap, dependencies, and dispatch order before starting work."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fnmatch
import hashlib
import json
import os
import re
import string
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

IGNORED_PATTERNS = [
    "memory/iterations/*.md",
    ".changeset/*.md",
]
# Suffixes that count as writing code (a normal-risk ticket that writes code
# needs an approach review). .tsx/.jsx/.cjs/.mts/.cts/.vue/.svelte are scripts
# or components with logic. .css is left out on purpose: a styles-only change
# is not held for an approach review.
CODE_EXTENSIONS = (
    ".py", ".sh", ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts",
    ".tsx", ".jsx", ".vue", ".svelte",
)
RELAY_STATE_PATTERN = re.compile(r"^relay-(\d+)\.json$")
CHARTER_PREFIX_RE = re.compile(
    r"^Worker prefix:\s*([a-z][a-z0-9]*)\b", re.MULTILINE
)
# Line formats the ticket sections accept. parse_issue_body and
# bad_section_lines share these so the gate and its report cannot disagree.
DEP_NONE_RE = re.compile(r"^[-*•]\s+无$")
DEP_ISSUE_RE = re.compile(r"^[-*•]\s+#\s*(\d+)$")
FILE_PATH_RE = re.compile(r"^[-*•]\s+`([^`]+)`$")
FILE_NONE_LINE = "- 无"
BAD_LINE_TEXT_MAX = 80
BAD_LINE_EXPECTED = {
    "依赖": "- #<单号> 或 - 无",
    "可写的文件": "- `<路径>` 或仅一行 - 无",
    "先后理由": "- #<单号>：<理由>",
    "可并行": "- #<单号>：<理由>",
    "负责": "- <文字>（恰好一行）",
    "修的测试": "- `<测试文件路径>`",
}
# Role letters that make a `<prefix>-<letter><N>` worker label count as work in
# flight: implement (x), test-writer (t), fixer (f), review (r), merge-main (m)
# and relay (q), as roles.json letters them. plan, plan-review, research and
# prod-evidence labels (p, n, s, e) do not hold a lane.
RUNNING_ROLE_LETTERS = "xtfrmq"
# Tickets created from this instant on (2026-11-15 00:00 Pacific, UTC-8) say who
# owns them (负责) and why each dependency comes first (先后理由).
ORDER_RULES_SINCE = datetime(2026, 11, 15, 8, 0, tzinfo=timezone.utc)
ORDER_SECTION = "先后理由"
PARALLEL_SECTION = "可并行"
OWNER_SECTION = "负责"
# A fix ticket lists the test files it repairs here (#1518); the relay reads the
# same lines to hold back blocked PRs whose failures it already covers.
FIXED_TESTS_SECTION = "修的测试"
ORDER_LINE_RE = re.compile(r"^[-*•]\s+#\s*(\d+)\s*[：:]\s*(\S.*)$")
OWNER_LINE_RE = re.compile(r"^[-*•]\s+(\S.*)$")
# Punctuation and whitespace trimmed from both ends of a 负责 line before two
# owners are compared.
OWNER_EDGE_CHARS = string.whitespace + string.punctuation + "，。、；：！？（）《》【】“”‘’…—·"
WAIT_REASON_MISSING = "未写理由"
# Tickets created before this instant are not held to the 值得做 and 合入后确认
# rules (2026-11-12 00:00 Pacific, UTC-8). Earlier tickets print exactly as before.
TICKET_RULES_SINCE = datetime(2026, 11, 12, 8, 0, tzinfo=timezone.utc)
TICKET_SOURCE_PREFIXES = ("来源：", "来源:")
OWNER_SOURCE_PREFIXES = ("来源：Owner", "来源:Owner")
# A source that is only a request number (#2754); go.py reads the same form.
REQUEST_SOURCE_RE = re.compile(r"^来源[：:]\s*R[0-9]+(?![0-9A-Za-z_])")
TICKET_WORTH_RE = re.compile(r"^值得做\s*[:：]\s*\S")
# A ticket whose approach deletes, stops, or changes existing capability says so
# with this line; it needs an approach review whatever its risk.
APPROACH_MARKER_RE = re.compile(r"^动已有能力\s*[:：]\s*是", re.MULTILINE)
GATE_REVIEWED_FILE = "gate-reviewed.json"
GATE_LAST_FILE = "gate-last.json"
MAIN_RED_FILE = "main-red"
DISPATCH_FILE = "dispatch.json"
PRIVACY_SCAN_SCRIPT = Path(__file__).resolve().parent / "privacy_scan.py"


def is_ignored_overlap_path(path: str) -> bool:
    normalized = os.path.normpath(path)
    for pattern in IGNORED_PATTERNS:
        if fnmatch.fnmatch(normalized, pattern) or fnmatch.fnmatch(path, pattern):
            return True
    return False


def is_code_path(path: str) -> bool:
    normalized = os.path.normpath(path).replace("\\", "/")
    if any(normalized.endswith(ext) for ext in CODE_EXTENSIONS):
        return True
    parts = normalized.split("/")
    if any(p in ("tools", "scripts") for p in parts[:-1]):
        return True
    return False


def parse_tab_issue_number(label: str, prefix: str | None = None) -> int | None:
    if not label:
        return None
    if prefix:
        pattern = re.compile(
            rf"^{re.escape(prefix)}-[{RUNNING_ROLE_LETTERS}](\d+)[b-z]?$"
        )
    else:
        pattern = re.compile(
            rf"^[a-zA-Z0-9_-]+-[{RUNNING_ROLE_LETTERS}](\d+)[b-z]?$"
        )
    m = pattern.match(label)
    if m:
        try:
            return int(m.group(1))
        except ValueError:
            return None
    return None


def get_running_issue_numbers(prefix: str | None = None) -> set[int]:
    running: set[int] = set()

    # Try herdr tab list
    try:
        res = subprocess.run(["herdr", "tab", "list"], capture_output=True, text=True)
        if res.returncode == 0 and res.stdout.strip():
            try:
                data = json.loads(res.stdout)
                tabs: list[Any] = []
                if isinstance(data, dict):
                    res_obj = data.get("result")
                    if isinstance(res_obj, dict):
                        tabs = res_obj.get("tabs", [])
                    else:
                        tabs = data.get("tabs", [])
                elif isinstance(data, list):
                    tabs = data
                for t in tabs:
                    if isinstance(t, dict):
                        lbl = t.get("label") or t.get("name") or t.get("title") or ""
                    elif isinstance(t, str):
                        lbl = t
                    else:
                        lbl = ""
                    num = parse_tab_issue_number(lbl, prefix)
                    if num is not None:
                        running.add(num)
            except json.JSONDecodeError:
                for line in res.stdout.splitlines():
                    for word in line.split():
                        num = parse_tab_issue_number(word, prefix)
                        if num is not None:
                            running.add(num)
    except Exception:
        pass

    # Try herdr agent list
    try:
        res = subprocess.run(["herdr", "agent", "list"], capture_output=True, text=True)
        if res.returncode == 0 and res.stdout.strip():
            try:
                data = json.loads(res.stdout)
                agents: list[Any] = []
                if isinstance(data, dict):
                    res_obj = data.get("result")
                    if isinstance(res_obj, dict):
                        agents = res_obj.get("agents", [])
                    else:
                        agents = data.get("agents", [])
                elif isinstance(data, list):
                    agents = data
                for a in agents:
                    if isinstance(a, dict):
                        name = a.get("name") or a.get("label") or ""
                    elif isinstance(a, str):
                        name = a
                    else:
                        name = ""
                    num = parse_tab_issue_number(name, prefix)
                    if num is not None:
                        running.add(num)
            except json.JSONDecodeError:
                for line in res.stdout.splitlines():
                    for word in line.split():
                        num = parse_tab_issue_number(word, prefix)
                        if num is not None:
                            running.add(num)
    except Exception:
        pass

    return running


def get_default_coord_dir() -> str | None:
    """Find the lead coordination directory from the current Git root."""
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
        )
    except Exception:
        return None
    if res.returncode != 0 or not res.stdout.strip():
        return None
    repo_root = res.stdout.strip()
    claude_coord = os.path.join(repo_root, ".claude", "coord")
    if os.path.isdir(claude_coord):
        return claude_coord
    return os.path.join(repo_root, ".scratch", "coord")


def get_charter_prefix(coord_dir: str | None) -> str | None:
    """Read the Worker prefix from the lead charter in coord_dir."""
    if not coord_dir:
        return None
    try:
        with open(
            os.path.join(coord_dir, "lead.md"), "r", encoding="utf-8"
        ) as handle:
            text = handle.read()
    except (OSError, UnicodeDecodeError):
        return None
    match = CHARTER_PREFIX_RE.search(text)
    return match.group(1) if match else None


def get_origin_repo() -> str | None:
    """Read owner/name from the current checkout's origin remote."""
    try:
        res = subprocess.run(
            ["git", "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
        )
    except Exception:
        return None
    if res.returncode != 0:
        return None
    url = res.stdout.strip()
    match = re.search(
        r"(?:github\.com[:/])([^/]+/[^/]+?)(?:\.git)?/?$",
        url,
    )
    return match.group(1) if match else None


def get_relay_issue_numbers(coord_dir: str | None) -> set[int]:
    """Read dispatched issue numbers from relay-<n>.json state files."""
    if not coord_dir or not os.path.isdir(coord_dir):
        return set()
    relayed: set[int] = set()
    for name in os.listdir(coord_dir):
        path = os.path.join(coord_dir, name)
        match = RELAY_STATE_PATTERN.fullmatch(name)
        if match and os.path.isfile(path):
            relayed.add(int(match.group(1)))
    return relayed


INFLIGHT_STEP_LABELS = {
    "waiting_implementer": "实现中",
    "waiting_review": "评审中",
    "waiting_fixer": "修复中",
    "merging": "合并中",
    "fast_check": "合并中",
}

STEP_ROLE_MAP = {
    "waiting_implementer": "implement",
    "waiting_review": "review",
    "waiting_fixer": "fixer",
    "waiting_test_writer": "test_writer",
}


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


def load_valid_watch_data(
    coord_dir: str | None, now: datetime | None = None
) -> dict[str, Any] | None:
    if not coord_dir or not os.path.isdir(coord_dir):
        return None
    watch_path = os.path.join(coord_dir, "watch.json")
    if not os.path.isfile(watch_path):
        return None
    try:
        with open(watch_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    if now is None:
        now = datetime.now(timezone.utc)

    # Watch.json is ignored if not updated within 15 minutes
    updated_at_raw = data.get("updated_at")
    updated_dt = parse_timestamp(updated_at_raw)
    if updated_dt is not None:
        if (now - updated_dt).total_seconds() > 15 * 60:
            return None
    else:
        try:
            mtime = os.path.getmtime(watch_path)
            if (now.timestamp() - mtime) > 15 * 60:
                return None
        except OSError:
            return None

    return data


def find_worker_stagnation_minutes(
    number: int,
    step: str,
    state: dict[str, Any],
    watch_data: dict[str, Any] | None,
    now: datetime | None = None,
) -> int | None:
    if not watch_data or not isinstance(watch_data, dict):
        return None
    workers = watch_data.get("workers")
    if not isinstance(workers, dict):
        workers = watch_data

    role = STEP_ROLE_MAP.get(step)
    candidate_names: list[str] = []

    if role:
        st_workers = state.get("workers")
        if isinstance(st_workers, dict):
            w_info = st_workers.get(role)
            if isinstance(w_info, dict) and w_info.get("name"):
                candidate_names.append(str(w_info["name"]).strip())
            if role == "test_writer":
                w_info2 = st_workers.get("test-writer")
                if isinstance(w_info2, dict) and w_info2.get("name"):
                    candidate_names.append(str(w_info2["name"]).strip())

    raw_ts: Any = None
    for name in candidate_names:
        if name in workers:
            w_val = workers[name]
            raw_ts = w_val.get("last_changed_at") if isinstance(w_val, dict) else w_val
            break

    if raw_ts is None and role:
        role_letter = {
            "implement": "x",
            "review": "r",
            "fixer": "f",
            "test_writer": "t",
        }.get(role)
        if role_letter:
            pat = re.compile(rf".*[-_]{role_letter}{number}(?:[b-z])?$")
            for k, v in workers.items():
                if pat.match(str(k)):
                    raw_ts = v.get("last_changed_at") if isinstance(v, dict) else v
                    break

    if raw_ts is None:
        pat_num = re.compile(rf".*[-_]?[a-z]?{number}(?:[b-z])?$")
        for k, v in workers.items():
            if pat_num.match(str(k)):
                raw_ts = v.get("last_changed_at") if isinstance(v, dict) else v
                break

    if raw_ts is None:
        for k in (str(number), f"#{number}"):
            if k in workers:
                v = workers[k]
                raw_ts = v.get("last_changed_at") if isinstance(v, dict) else v
                break

    if raw_ts is None:
        return None

    last_dt = parse_timestamp(raw_ts)
    if last_dt is None:
        return None

    if now is None:
        now = datetime.now(timezone.utc)

    elapsed = (now - last_dt).total_seconds()
    minutes = int(elapsed // 60)
    if minutes >= 15:
        return minutes
    return None


def describe_inflight_relay(
    number: int,
    state: dict[str, Any] | None,
    watch_data: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> str | None:
    """Render one relay state as a single status line, or None when merged."""
    data = state if isinstance(state, dict) else {}
    step = str(data.get("step") or "").strip()
    if step == "merged":
        return None
    phase = INFLIGHT_STEP_LABELS.get(step, step or "未知")

    details: list[str] = []
    round_num = data.get("round")
    if isinstance(round_num, int) and round_num > 0:
        details.append(f"第 {round_num} 轮")
    pr = data.get("pr")
    if isinstance(pr, int) and pr > 0:
        details.append(f"PR #{pr}")

    stagnant_min = find_worker_stagnation_minutes(number, step, data, watch_data, now)
    if stagnant_min is not None:
        details.append(f"{stagnant_min} 分钟没动静")

    line = f"在跑：#{number} {phase}"
    if details:
        line += f"（{'，'.join(details)}）"
    return line


def read_inflight_lines(
    coord_dir: str | None, now: datetime | None = None
) -> list[str]:
    """Read relay-<n>.json files and describe every relay that is not merged."""
    if not coord_dir or not os.path.isdir(coord_dir):
        return []
    watch_data = load_valid_watch_data(coord_dir, now)
    entries: list[tuple[int, str]] = []
    for name in os.listdir(coord_dir):
        match = RELAY_STATE_PATTERN.fullmatch(name)
        if match:
            entries.append((int(match.group(1)), name))
    lines: list[str] = []
    for number, name in sorted(entries):
        path = os.path.join(coord_dir, name)
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as handle:
                state = json.load(handle)
        except Exception:
            state = {}
        line = describe_inflight_relay(
            number, state, watch_data=watch_data, now=now
        )
        if line is not None:
            lines.append(line)
    return lines


class GhError(Exception):
    """A gh call failed after its retry, or printed output the gate cannot use.

    str() is the complete line the gate prints: ``gh <what>: <detail>``.
    The gate prints nothing it would derive from such a call (no startable:).
    """


def run_gh_json(
    variants: list[list[str]], expected: type, what: str
) -> Any:
    """Run gh through each command variant in order until one prints JSON of ``expected``."""
    detail = ""
    for cmd in variants:
        try:
            res = subprocess.run(cmd, capture_output=True, text=True)
        except OSError as exc:
            detail = str(exc)
            continue
        if res.returncode != 0:
            stderr_lines = (res.stderr or "").splitlines()
            first_line = next((ln.strip() for ln in stderr_lines if ln.strip()), "")
            detail = first_line or f"退出码 {res.returncode}"
            continue
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError:
            detail = "输出不是 JSON"
            continue
        if isinstance(data, expected):
            return data
        detail = "输出的 JSON 类型不对"
    raise GhError(f"gh {what}: {detail}")


def fetch_issues(repo: str) -> list[dict[str, Any]]:
    base = [
        "gh",
        "issue",
        "list",
        "--repo",
        repo,
        "--state",
        "open",
        "--label",
        "ready-for-agent",
        "--json",
        "number,title,body,labels,state,updatedAt,createdAt",
    ]
    variants = [base + ["--limit", "1000"], base]
    return run_gh_json(variants, list, "issue list")


def fetch_open_issue_metadata(repo: str) -> list[dict[str, Any]]:
    base = [
        "gh",
        "issue",
        "list",
        "--repo",
        repo,
        "--state",
        "open",
        "--json",
        "number,title,labels,updatedAt,body,createdAt",
    ]
    # Fallback without --limit for older gh versions
    variants = [base + ["--limit", "1000"], base]
    return run_gh_json(variants, list, "issue list")


def fetch_issue_view(repo: str, issue_number: int) -> dict[str, Any]:
    cmd = [
        "gh",
        "issue",
        "view",
        str(issue_number),
        "--repo",
        repo,
        "--json",
        "number,title,body,labels,state,updatedAt,createdAt",
    ]
    return run_gh_json([cmd, cmd], dict, f"issue view #{issue_number}")


def fetch_issue_rest(repo: str, issue_number: int) -> dict[str, Any]:
    """One REST read of an issue; gives ``updated_at`` and the raw ``body``."""
    cmd = ["gh", "api", f"repos/{repo}/issues/{issue_number}"]
    return run_gh_json([cmd, cmd], dict, "issue")


def extract_label_names(issue: dict[str, Any]) -> list[str]:
    raw_labels = issue.get("labels", [])
    names: list[str] = []
    if isinstance(raw_labels, list):
        for lbl in raw_labels:
            if isinstance(lbl, dict):
                name = lbl.get("name")
                if name:
                    names.append(str(name))
            elif isinstance(lbl, str) and lbl:
                names.append(lbl)
    return names


def format_new_issue_line(
    iss: dict[str, Any],
    labels: list[str],
    scan_privacy: bool,
    privacy_since: datetime | None,
) -> tuple[str, bool, bool]:
    """Return ``(line, record_in_seen, inconclusive)`` for one reported issue."""
    num = iss["number"]
    label_text = ",".join(labels)
    if scan_privacy:
        try:
            leaks = privacy_classes(iss, privacy_since)
        except PrivacyScanError:
            return f"new: #{num} *** labels={label_text} 隐私=没有结论", False, True
        if leaks:
            return (
                f"new: #{num} *** labels={label_text} 隐私={','.join(leaks)}",
                False,
                False,
            )
    title = str(iss.get("title", "") or "").strip()
    return f"new: #{num} {title} labels={label_text}", True, False


def emit_new_issues(lines: list[str], no_verdict: int) -> int:
    """Print ``new:`` lines and exit 2 with one fixed stderr line when any scan failed."""
    for line in lines:
        print(line)
    sys.stdout.flush()
    if no_verdict:
        print(f"error: 隐私扫描没有结论：{no_verdict} 张", file=sys.stderr)
        sys.stderr.flush()
        return 2
    return 0


def check_and_update_new_issues(
    repo: str, coord_dir: str | None
) -> tuple[list[str], int]:
    """Report open issues that are unseen or whose label set changed.

    Returns ``(lines, no_verdict_count)``. When ``dispatch.json`` sets
    ``privacy`` to ``required``, each reported issue at or after
    ``privacy_since`` is scanned via ``privacy_classes``; hits and inconclusive
    scans mask the title as ``***`` and are not recorded in ``gate-seen.json``.
    gate-seen.json maps issue number to ``{"labels": [sorted label names]}``.
    Older records hold an updatedAt string; those numbers count as seen with
    unknown labels, so they are not reported once, and are rewritten here.
    """
    scan_privacy, privacy_since = load_privacy_settings(coord_dir)
    gate_seen_path = (
        os.path.join(coord_dir, "gate-seen.json") if coord_dir else None
    )
    seen: dict[str, Any] = {}
    if gate_seen_path and os.path.isfile(gate_seen_path):
        try:
            with open(gate_seen_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    seen = {str(k): v for k, v in data.items()}
        except Exception:
            seen = {}

    issues = fetch_open_issue_metadata(repo)
    new_items: list[tuple[int, str]] = []
    no_verdict = 0
    changed = False
    for iss in issues:
        if iss.get("state", "OPEN").upper() == "CLOSED":
            continue
        num = iss.get("number")
        if num is None:
            continue
        num_str = str(num)
        labels = extract_label_names(iss)
        label_key = sorted(labels)
        prev = seen.get(num_str)
        if isinstance(prev, dict) and isinstance(prev.get("labels"), list):
            if sorted(str(name) for name in prev["labels"]) == label_key:
                continue
        elif isinstance(prev, str):
            # Old record: seen before, labels unknown. Record labels, do not report.
            seen[num_str] = {"labels": label_key}
            changed = True
            continue
        line, record_in_seen, inconclusive = format_new_issue_line(
            iss, labels, scan_privacy, privacy_since
        )
        new_items.append((num, line))
        if inconclusive:
            no_verdict += 1
        if record_in_seen:
            seen[num_str] = {"labels": label_key}
            changed = True

    new_items.sort(key=lambda x: x[0])
    if changed and gate_seen_path:
        try:
            os.makedirs(os.path.dirname(gate_seen_path), exist_ok=True)
            with open(gate_seen_path, "w", encoding="utf-8") as f:
                json.dump(seen, f, indent=2, ensure_ascii=False)
                f.write("\n")
        except Exception as e:
            sys.stderr.write(f"warning: failed to write {gate_seen_path}: {e}\n")

    return [line for _, line in new_items], no_verdict


def run_new(repo: str, coord_dir: str | None) -> int:
    lines, no_verdict = check_and_update_new_issues(repo, coord_dir)
    return emit_new_issues(lines, no_verdict)


WAIT_NEW_MAX_FAILURES = 3


def run_wait_new(
    repo: str, coord_dir: str | None, interval: float
) -> int:
    failures = 0
    try:
        while True:
            try:
                lines, no_verdict = check_and_update_new_issues(repo, coord_dir)
            except GhError as exc:
                # One failed check is not an empty repository: say so and try
                # again at the next interval. Only a run of failures stops.
                failures += 1
                if failures >= WAIT_NEW_MAX_FAILURES:
                    print(f"error: {exc}", file=sys.stderr)
                    sys.stderr.flush()
                    return 2
                print(f"warning: {exc}，{interval:g} 秒后重试", file=sys.stderr)
                sys.stderr.flush()
                time.sleep(interval)
                continue
            failures = 0
            if lines or no_verdict:
                return emit_new_issues(lines, no_verdict)
            time.sleep(interval)
    except KeyboardInterrupt:
        return 0


def write_json_atomically(
    path: str, data: dict[str, Any], prefix: str | None = None
) -> None:
    """Replace ``path`` with ``data`` through a temporary file in the same directory."""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    if prefix is None:
        base = os.path.splitext(os.path.basename(path))[0]
        prefix = f".{base}-"
    fd, tmp_path = tempfile.mkstemp(
        dir=parent or None, prefix=prefix, suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def build_gate_last_payload(
    repo: str,
    running: list[int],
    startable: list[int],
    review_needed: list[int],
    dep_waits: list[tuple[int, int, str]],
    lane_waits: dict[tuple[int, int], str],
    missing_reports: list[tuple[int, str]],
) -> dict[str, Any]:
    """Construct the snapshot structure recorded in gate-last.json."""
    wait_entries: list[dict[str, Any]] = []
    seen_wait: set[tuple[int, str]] = set()
    for w_num, dep_num, reason in dep_waits:
        key = (w_num, f"等 #{dep_num} 合入：{reason}")
        if key not in seen_wait:
            seen_wait.add(key)
            wait_entries.append({"issue": w_num, "reason": key[1]})
    for (w_num, h_num), w_path in sorted(lane_waits.items()):
        key = (w_num, f"同车道 #{h_num} {w_path}")
        if key not in seen_wait:
            seen_wait.add(key)
            wait_entries.append({"issue": w_num, "reason": key[1]})
    wait_entries.sort(key=lambda x: (x["issue"], x["reason"]))

    missing_entries: list[dict[str, Any]] = []
    seen_missing: set[tuple[int, str]] = set()
    for m_num, m_section in sorted(missing_reports):
        key = (m_num, m_section)
        if key not in seen_missing:
            seen_missing.add(key)
            missing_entries.append({"issue": m_num, "what": m_section})

    return {
        "version": 1,
        "at": datetime.now(timezone.utc).isoformat(),
        "repo": repo,
        "running": sorted(running),
        "startable": sorted(startable),
        "review_needed": sorted(review_needed),
        "wait": wait_entries,
        "missing": missing_entries,
    }


def run_reviewed(repo: str, coord_dir: str | None, numbers: list[int]) -> int:
    """Record that each ticket's approach was reviewed at its current body.

    Each ticket gets one REST read. Tickets that read cleanly are written even
    when another one fails; any failure makes the exit code 2.
    """
    if not coord_dir:
        print("error: 没有协调目录，gate-reviewed.json 写不了", file=sys.stderr)
        return 2
    data = read_gate_reviewed_file(coord_dir)
    if data is None:
        print("error: gate-reviewed.json 读不了，未覆盖", file=sys.stderr)
        return 2
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    recorded: list[int] = []
    errors: list[str] = []
    for number in numbers:
        try:
            issue = fetch_issue_rest(repo, number)
        except GhError as exc:
            errors.append(f"error: #{number} {exc}")
            continue
        updated = issue.get("updated_at")
        if not isinstance(updated, str):
            errors.append(f"error: #{number} gh issue: 输出里没有 updated_at")
            continue
        data[str(number)] = {
            "updatedAt": updated,
            "body_sha256": body_digest(issue.get("body")),
            "reviewed_at": now,
        }
        recorded.append(number)
    if recorded:
        try:
            write_json_atomically(os.path.join(coord_dir, GATE_REVIEWED_FILE), data)
        except OSError as exc:
            errors.append(f"error: gate-reviewed.json 写不了: {exc}")
            recorded = []
    for number in recorded:
        print(f"reviewed: #{number}")
    for line in errors:
        print(line, file=sys.stderr)
    return 2 if errors else 0


def has_ready_for_agent_label(issue: dict[str, Any]) -> bool:
    labels = issue.get("labels", [])
    if isinstance(labels, list):
        for lbl in labels:
            if isinstance(lbl, dict) and lbl.get("name") == "ready-for-agent":
                return True
            if isinstance(lbl, str) and lbl == "ready-for-agent":
                return True
    return False


def split_sections(body: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current_section: str | None = None
    header_pattern = re.compile(r"^##\s+(.+)$")

    for raw_line in body.splitlines():
        line = raw_line.rstrip()
        match = header_pattern.match(line)
        if match:
            current_section = match.group(1).strip()
            if current_section not in sections:
                sections[current_section] = []
        elif current_section is not None:
            sections[current_section].append(raw_line)

    return sections


def is_low_risk(body: str) -> bool:
    sections = split_sections(body)
    if "风险" in sections:
        for raw_line in sections["风险"]:
            line = raw_line.strip()
            if not line:
                continue
            if re.search(r"风险\s*[:：]\s*(?:普通|高)", line) or re.search(
                r"\b(?:high|normal)\b", line, re.IGNORECASE
            ):
                return False
            if re.search(r"风险\s*[:：]\s*低", line):
                return True
            if re.search(r"\blow\b", line, re.IGNORECASE):
                return True
            if (
                re.match(r"^[-*•]?\s*低\b", line)
                or re.match(r"^[-*•]?\s*低[。，（( ]", line)
                or line == "低"
            ):
                return True
        return False
    if re.search(r"风险\s*[:：]\s*低", body):
        return True
    if re.search(r"\brisk\s*[:：]\s*low\b", body, re.IGNORECASE):
        return True
    return False


def risk_tier(body: str) -> str | None:
    """Return "low", "normal", "high", or None when the risk cannot be read."""
    if is_low_risk(body):
        return "low"
    sections = split_sections(body)
    if "风险" in sections:
        for raw_line in sections["风险"]:
            line = raw_line.strip()
            if not line:
                continue
            m = re.match(
                r"^(?:[-*•]\s*)?(高|普通|high|normal)(?:$|[\s。，,．.（(])",
                line,
                re.IGNORECASE,
            )
            if m:
                return "high" if m.group(1).lower() in ("高", "high") else "normal"
            break
    m = re.search(r"风险\s*[:：]\s*(高|普通)", body)
    if m:
        return "high" if m.group(1) == "高" else "normal"
    m = re.search(r"\brisk\s*[:：]\s*(high|normal)\b", body, re.IGNORECASE)
    if m:
        return "high" if m.group(1).lower() == "high" else "normal"
    return None


def is_soft_risk(tier: str | None) -> bool:
    """Low and normal risk tickets may overlap; only a hint is printed."""
    return tier in ("low", "normal")


def parse_issue_body(
    body: str,
) -> tuple[list[int] | None, list[str] | None, list[str]]:
    """Parse body for dependencies and writable files.

    Returns:
        (dependencies, writable_files, missing_sections)
    """
    sections = split_sections(body)
    missing: list[str] = []

    # 1. Parse 依赖
    dependencies: list[int] | None = None
    if "依赖" not in sections:
        missing.append("依赖")
    else:
        dep_lines = [line.strip() for line in sections["依赖"] if line.strip()]
        if not dep_lines:
            missing.append("依赖")
        else:
            deps: list[int] = []
            valid = True
            for line in dep_lines:
                if DEP_NONE_RE.match(line):
                    continue
                m = DEP_ISSUE_RE.match(line)
                if m:
                    deps.append(int(m.group(1)))
                else:
                    valid = False
                    break
            if not valid:
                missing.append("依赖")
            else:
                dependencies = deps

    # 2. Parse 可写的文件
    writable_files: list[str] | None = None
    if "可写的文件" not in sections:
        missing.append("可写的文件")
    else:
        file_lines = [line.strip() for line in sections["可写的文件"] if line.strip()]
        if not file_lines:
            missing.append("可写的文件")
        elif file_lines == [FILE_NONE_LINE]:
            # A ticket that changes no repository file (for example research)
            writable_files = []
        else:
            files: list[str] = []
            valid = True
            for line in file_lines:
                m = FILE_PATH_RE.match(line)
                if m:
                    files.append(os.path.normpath(m.group(1).strip()))
                else:
                    valid = False
                    break
            if not valid:
                missing.append("可写的文件")
            else:
                writable_files = files

    return dependencies, writable_files, missing


def bad_section_lines(body: str) -> list[tuple[str, str]]:
    """Return (section, line) for each line of 依赖 or 可写的文件 the parser rejects.

    A section that is absent, or has no bad line, contributes nothing.
    """
    sections = split_sections(body)
    bad: list[tuple[str, str]] = []
    if "依赖" in sections:
        for raw_line in sections["依赖"]:
            line = raw_line.strip()
            if line and not (DEP_NONE_RE.match(line) or DEP_ISSUE_RE.match(line)):
                bad.append(("依赖", line))
    if "可写的文件" in sections:
        file_lines = [raw.strip() for raw in sections["可写的文件"] if raw.strip()]
        if file_lines != [FILE_NONE_LINE]:
            for line in file_lines:
                if not FILE_PATH_RE.match(line):
                    bad.append(("可写的文件", line))
    for section in (ORDER_SECTION, PARALLEL_SECTION):
        if section in sections:
            for raw_line in sections[section]:
                line = raw_line.strip()
                if line and not ORDER_LINE_RE.match(line):
                    bad.append((section, line))
    if FIXED_TESTS_SECTION in sections:
        for raw_line in sections[FIXED_TESTS_SECTION]:
            line = raw_line.strip()
            if line and not FILE_PATH_RE.match(line):
                bad.append((FIXED_TESTS_SECTION, line))
    if OWNER_SECTION in sections:
        owner_lines = [raw.strip() for raw in sections[OWNER_SECTION] if raw.strip()]
        if len(owner_lines) > 1:
            bad.extend((OWNER_SECTION, line) for line in owner_lines)
        elif owner_lines and owner_text(body) is None:
            bad.append((OWNER_SECTION, owner_lines[0]))
    return bad


def fixed_tests_missing(body: str) -> list[str]:
    """`修的测试` when the section is there but is not a list of `- `path`` lines.

    A ticket without the section is an ordinary ticket and is not asked for one.
    """
    sections = split_sections(body)
    if FIXED_TESTS_SECTION not in sections:
        return []
    lines = [raw.strip() for raw in sections[FIXED_TESTS_SECTION] if raw.strip()]
    if lines and all(FILE_PATH_RE.match(line) for line in lines):
        return []
    return [FIXED_TESTS_SECTION]


def preamble_lines(body: str) -> list[str]:
    """Stripped lines before the first ``## `` heading: the ticket's opening paragraph."""
    lines: list[str] = []
    for raw_line in body.splitlines():
        if re.match(r"^##\s+", raw_line.rstrip()):
            break
        lines.append(raw_line.strip())
    return lines


def policy_missing(issue: dict[str, Any]) -> list[str]:
    """Sections the ticket rules of TICKET_RULES_SINCE add to a ticket.

    A ticket not from the Owner (``来源：Owner …`` or ``来源：R<n>``) needs a
    ``值得做：`` line before its first heading; a normal or high risk ticket
    needs a non-empty ``## 合入后确认`` section. A ticket with no readable ``createdAt`` counts as old and is exempt.
    """
    created = parse_timestamp(issue.get("createdAt"))
    if created is None or created < TICKET_RULES_SINCE:
        return []
    body = issue.get("body", "") or ""
    missing: list[str] = []
    opening = preamble_lines(body)
    source = next((ln for ln in opening if ln.startswith(TICKET_SOURCE_PREFIXES)), None)
    from_owner = source is not None and (
        source.startswith(OWNER_SOURCE_PREFIXES)
        or REQUEST_SOURCE_RE.match(source) is not None
    )
    if not from_owner and not any(TICKET_WORTH_RE.match(ln) for ln in opening):
        missing.append("值得做")
    if risk_tier(body) in ("normal", "high"):
        after = split_sections(body).get("合入后确认", [])
        if not any(raw.strip() for raw in after):
            missing.append("合入后确认")
    return missing


class PrivacySettingError(Exception):
    """dispatch.json does not say clearly whether to scan; str() is the ``missing:`` line."""


class PrivacyScanError(Exception):
    """privacy_scan.py gave no verdict (exit 2 or no start), which never counts as clean."""


def load_privacy_settings(coord_dir: str | None) -> tuple[bool, datetime | None]:
    """Read (scan tickets, privacy_since) from dispatch.json; a missing file means off."""
    if not coord_dir:
        return False, None
    try:
        with open(os.path.join(coord_dir, DISPATCH_FILE), "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return False, None
    except (OSError, ValueError):
        raise PrivacySettingError("missing: dispatch.json 不是合法的 JSON") from None
    if not isinstance(data, dict):
        raise PrivacySettingError("missing: dispatch.json 顶层必须是对象")
    privacy = data.get("privacy", "off")
    if privacy not in ("off", "required"):
        raise PrivacySettingError("missing: dispatch.json privacy（须为 off 或 required）")
    if privacy == "off":
        return False, None
    raw_since = data.get("privacy_since")
    if raw_since is None:
        return True, None
    since = parse_timestamp(raw_since) if isinstance(raw_since, str) else None
    if since is None:
        raise PrivacySettingError("missing: dispatch.json privacy_since（须为 ISO 时间）")
    return True, since


def privacy_classes(issue: dict[str, Any], since: datetime | None) -> list[str]:
    """Privacy classes found in a ticket's title and body, each once; never the values.

    A ticket created before ``since`` is not scanned. One with no readable
    ``createdAt`` is scanned.
    """
    created = parse_timestamp(issue.get("createdAt"))
    if since is not None and created is not None and created < since:
        return []
    text = f"{issue.get('title') or ''}\n\n{issue.get('body') or ''}".replace("\r\n", "\n")
    try:
        res = subprocess.run(
            [sys.executable, "-I", str(PRIVACY_SCAN_SCRIPT), "text"],
            input=text.encode("utf-8", "replace"),
            capture_output=True,
        )
    except OSError as exc:
        raise PrivacyScanError(str(exc)) from None
    classes = list(
        dict.fromkeys(
            line.split()[0]
            for line in res.stdout.decode("utf-8", "replace").splitlines()
            if line.strip()
        )
    )
    if res.returncode == 0 and not classes:
        return []
    if res.returncode == 1 and classes:
        return classes
    errors = res.stderr.decode("utf-8", "replace").strip().splitlines()
    raise PrivacyScanError(errors[0] if errors else f"退出码 {res.returncode}")


def parse_order_reasons(body: str) -> dict[int, str]:
    """Map each dependency number in 先后理由 to its written reason; the first line wins."""
    reasons: dict[int, str] = {}
    for raw_line in split_sections(body).get(ORDER_SECTION, []):
        m = ORDER_LINE_RE.match(raw_line.strip())
        if m:
            reasons.setdefault(int(m.group(1)), m.group(2).strip())
    return reasons


def parallel_partners(body: str) -> set[int]:
    """Ticket numbers that this body's 可并行 section says can run alongside it."""
    partners: set[int] = set()
    for raw_line in split_sections(body).get(PARALLEL_SECTION, []):
        m = ORDER_LINE_RE.match(raw_line.strip())
        if m:
            partners.add(int(m.group(1)))
    return partners


def owner_text(body: str) -> str | None:
    """The text of the single 负责 line, or None unless the section holds exactly one `- <文字>` line."""
    lines = [raw.strip() for raw in split_sections(body).get(OWNER_SECTION, []) if raw.strip()]
    if len(lines) != 1:
        return None
    m = OWNER_LINE_RE.match(lines[0])
    return m.group(1).strip() if m else None


def owner_key(text: str) -> str:
    """Compare form of a 负责 text: spaces folded, outer punctuation dropped, ASCII lowercased."""
    folded = re.sub(r"\s+", " ", text).strip(OWNER_EDGE_CHARS)
    return re.sub(r"[A-Z]", lambda m: m.group(0).lower(), folded)


def order_missing(issue: dict[str, Any], body: str, deps: list[int] | None) -> list[str]:
    """Sections the ORDER_RULES_SINCE rules add: 负责, and a 先后理由 line per dependency.

    A ticket with no readable ``createdAt`` counts as old and is exempt.
    """
    created = parse_timestamp(issue.get("createdAt"))
    if created is None or created < ORDER_RULES_SINCE:
        return []
    missing: list[str] = []
    if owner_text(body) is None:
        missing.append(OWNER_SECTION)
    reasons = parse_order_reasons(body)
    for dep in deps or []:
        if dep not in reasons:
            missing.append(f"{ORDER_SECTION} #{dep}")
    return missing


def body_digest(body: str | None) -> str:
    """sha256 of an issue body: null is empty, CRLF is LF, outer whitespace is trimmed."""
    text = (body or "").replace("\r\n", "\n").strip()
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def read_gate_reviewed_file(coord_dir: str) -> dict[str, Any] | None:
    """Parse gate-reviewed.json; None when it is missing, unreadable, or not a JSON object."""
    path = os.path.join(coord_dir, GATE_REVIEWED_FILE)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def load_gate_reviewed(coord_dir: str | None) -> dict[str, dict[str, str]]:
    """Map issue number to the review record the gate compares against.

    Three record forms are read: ``{"body_sha256": ...}`` (current, compared
    by body digest), ``{"updatedAt": ...}`` (compared by updatedAt), and a bare
    timestamp string (older form, read as updatedAt). A missing or unreadable
    gate-reviewed.json records nothing, so every ticket that needs a review is
    reported again.
    """
    if not coord_dir:
        return {}
    data = read_gate_reviewed_file(coord_dir)
    if not data:
        return {}
    reviewed: dict[str, dict[str, str]] = {}
    for key, record in data.items():
        if isinstance(record, str):
            reviewed[str(key)] = {"updatedAt": record}
        elif isinstance(record, dict):
            kept = {
                name: record[name]
                for name in ("updatedAt", "body_sha256")
                if isinstance(record.get(name), str)
            }
            if kept:
                reviewed[str(key)] = kept
    return reviewed


def review_record_matches(
    record: dict[str, str] | None, issue: dict[str, Any], body: str
) -> bool:
    """True when the recorded review still covers this ticket.

    A record with a body digest is judged by the body alone, so comments,
    labels, and assignees do not reopen it. Otherwise the updatedAt must match.
    """
    if record is None:
        return False
    if "body_sha256" in record:
        return record["body_sha256"] == body_digest(body)
    updated = issue.get("updatedAt")
    return isinstance(updated, str) and record.get("updatedAt") == updated


def read_main_red_fix_issue(coord_dir: str | None) -> int | None:
    """Return the fix_issue number of an active main-red marker, if any."""
    if not coord_dir:
        return None
    path = os.path.join(coord_dir, MAIN_RED_FILE)
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("fix_issue") is None:
        return None
    text = str(data["fix_issue"]).strip().lstrip("#")
    return int(text) if text.isdigit() else None


def needs_approach_review(
    issue: dict[str, Any],
    body: str,
    writable: list[str] | None,
    reviewed: dict[str, dict[str, str]],
) -> bool:
    """True when a not-yet-dispatched ticket needs an approach review before dispatch.

    Needed for a normal-risk ticket that writes code, or for any ticket whose
    body carries ``动已有能力：是``. Only tickets under TICKET_RULES_SINCE are
    held; the caller skips dispatched tickets and the main-red fix issue.
    """
    created = parse_timestamp(issue.get("createdAt"))
    if created is None or created < TICKET_RULES_SINCE:
        return False
    normal_code = risk_tier(body) == "normal" and any(
        is_code_path(f) for f in (writable or [])
    )
    if not (normal_code or APPROACH_MARKER_RE.search(body)):
        return False
    record = reviewed.get(str(issue["number"]))
    return not review_record_matches(record, issue, body)


def main() -> int:
    try:
        return run_main()
    except GhError as exc:
        # A failed gh call stops the gate before anything is printed:
        # no startable: line is ever derived from missing data.
        print(f"error: {exc}", file=sys.stderr)
        sys.stderr.flush()
        return 2
    except PrivacySettingError as exc:
        print(exc)
        return 2
    except PrivacyScanError as exc:
        print(f"error: 隐私扫描没有结果，不放行：{exc}", file=sys.stderr)
        return 2


def run_main() -> int:
    parser = argparse.ArgumentParser(
        description="Check ticket overlap, dependencies, and dispatch order."
    )
    parser.add_argument(
        "--repo",
        default=None,
        help="Repository owner/name (defaults to origin)",
    )
    parser.add_argument(
        "--issue",
        nargs="*",
        type=int,
        action="extend",
        default=None,
        help="Specific issue numbers to check",
    )
    parser.add_argument(
        "--prefix",
        default=None,
        help="Worker prefix (e.g. ab)",
    )
    parser.add_argument(
        "--coord-dir",
        default=None,
        help="Lead coordination directory; defaults to the repository's active coord dir",
    )
    parser.add_argument(
        "--inflight",
        action="store_true",
        help="Print one line per in-flight relay instead of running the gate",
    )
    parser.add_argument(
        "--new",
        action="store_true",
        help="List unseen open tickets and open tickets whose labels changed; update gate-seen.json",
    )
    parser.add_argument(
        "--reviewed",
        nargs="+",
        type=int,
        default=None,
        metavar="ISSUE",
        help="Record that these tickets' approach was reviewed at their current body; runs no gate",
    )
    parser.add_argument(
        "--wait-new",
        action="store_true",
        help="Wait in background for unseen open tickets or label changes and exit upon finding any",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=600.0,
        help="Polling interval in seconds for --wait-new (default: 600)",
    )
    parser.add_argument(
        "--check",
        type=int,
        default=None,
        metavar="ISSUE",
        help="Check whether a specific ticket can be dispatched, exit 0 if startable, 3 if not",
    )
    args = parser.parse_args()

    if args.check is not None and args.issue:
        parser.error("cannot combine --check with --issue")

    coord_dir = args.coord_dir or get_default_coord_dir()
    if args.inflight:
        lines = read_inflight_lines(coord_dir)
        for line in lines or ["在跑：无"]:
            print(line)
        return 0

    repo = args.repo or get_origin_repo()
    if not repo:
        parser.error("the following arguments are required: --repo")

    if args.reviewed:
        return run_reviewed(repo, coord_dir, args.reviewed)

    if args.new:
        return run_new(repo, coord_dir)

    if args.wait_new:
        return run_wait_new(repo, coord_dir, args.interval)

    scan_privacy, privacy_since = load_privacy_settings(coord_dir)

    # 1. Worker tabs (running-role labels) and relay state files name the tickets in flight
    prefix = args.prefix or get_charter_prefix(coord_dir)
    relay_issue_nums = get_relay_issue_numbers(coord_dir)
    named_in_flight = get_running_issue_numbers(prefix) | relay_issue_nums

    # 2. Fetch issues from repo
    issues_list = fetch_issues(repo)
    known_issues: dict[int, dict[str, Any]] = {
        iss["number"]: iss for iss in issues_list if "number" in iss
    }

    # If specific issues requested, filter target set
    target_numbers: set[int] | None = set(args.issue) if args.issue else None

    # Helper to retrieve an issue (from known_issues or gh view)
    def get_issue(num: int) -> dict[str, Any] | None:
        if num in known_issues:
            return known_issues[num]
        fetched = fetch_issue_view(repo, num)
        if fetched:
            known_issues[num] = fetched
            return fetched
        return None

    # A named ticket is in flight only while its issue is open: a closed issue holds no lane.
    running_issue_nums: set[int] = set()
    running_bodies: dict[int, str] = {}
    for r_num in sorted(named_in_flight):
        r_issue = get_issue(r_num)
        if r_issue and r_issue.get("state", "OPEN").upper() == "OPEN":
            running_issue_nums.add(r_num)
            running_bodies[r_num] = r_issue.get("body", "") or ""

    is_check_ready = True
    if args.check is not None:
        check_iss = get_issue(args.check)
        if (
            not check_iss
            or check_iss.get("state", "OPEN").upper() != "OPEN"
            or not has_ready_for_agent_label(check_iss)
        ):
            is_check_ready = False

    # Load file scopes for running issues
    running_files: dict[int, set[str]] = {}
    running_risk: dict[int, str | None] = {}
    for r_num in sorted(running_issue_nums):
        r_body = running_bodies[r_num]
        running_risk[r_num] = risk_tier(r_body)
        _, r_wfiles, _ = parse_issue_body(r_body)
        if r_wfiles:
            filtered = {
                f for f in r_wfiles if not is_ignored_overlap_path(f)
            }
            running_files[r_num] = filtered

    # Determine candidate issues:
    # - Has label 'ready-for-agent'
    # - Is OPEN
    # - Not currently running
    # - Matches target_numbers if specified
    all_candidates: list[dict[str, Any]] = []
    for num, iss in known_issues.items():
        if target_numbers is not None and num not in target_numbers:
            continue
        if not has_ready_for_agent_label(iss):
            continue
        if iss.get("state", "OPEN").upper() != "OPEN":
            continue
        all_candidates.append(iss)

    all_candidates.sort(key=lambda x: x["number"])

    # 负责 is a ticket's owner. Two tickets with the same owner (compared in
    # owner_key form) are one piece of work: the smallest number keeps it and each
    # later candidate is reported and not startable. Tickets in flight count.
    owner_bodies: dict[int, str] = dict(running_bodies)
    for cand in all_candidates:
        if cand["number"] not in running_issue_nums:
            owner_bodies[cand["number"]] = cand.get("body", "") or ""
    owner_holders: dict[str, list[int]] = {}
    for num, body in owner_bodies.items():
        text = owner_text(body)
        if text is not None:
            owner_holders.setdefault(owner_key(text), []).append(num)
    duplicate_owner: dict[int, int] = {}
    for holders in owner_holders.values():
        keeper = min(holders)
        for num in holders:
            if num != keeper and num not in running_issue_nums:
                duplicate_owner[num] = keeper

    # Parse and validate each candidate
    missing_reports: list[tuple[int, str]] = []
    bad_reports: list[tuple[int, str, str]] = []
    risk_reports: list[tuple[int, str]] = []
    dep_waits: list[tuple[int, int, str]] = []
    eligible_candidates: list[dict[str, Any]] = []
    candidate_files: dict[int, set[str]] = {}
    candidate_code: dict[int, set[str]] = {}
    candidate_risk: dict[int, str | None] = {}
    candidate_bodies: dict[int, str] = {}
    # Tickets already dispatched, and the main-red fix issue, skip the approach review.
    reviewed = load_gate_reviewed(coord_dir)
    review_skip = set(relay_issue_nums)
    main_red_fix = read_main_red_fix_issue(coord_dir)
    if main_red_fix is not None:
        review_skip.add(main_red_fix)
    review_needed: set[int] = set()

    for cand in all_candidates:
        num = cand["number"]
        body = cand.get("body", "") or ""
        deps, wfiles, missing = parse_issue_body(body)
        missing = (
            missing
            + policy_missing(cand)
            + order_missing(cand, body, deps)
            + fixed_tests_missing(body)
        )
        leaks = privacy_classes(cand, privacy_since) if scan_privacy else []
        missing += [f"隐私 {cls}" for cls in leaks]

        # A ticket with a privacy hit prints none of its own text.
        if is_low_risk(body) and wfiles and not leaks:
            for f in wfiles:
                if is_code_path(f):
                    risk_reports.append((num, f))

        for b_section, b_line in bad_section_lines(body):
            bad_reports.append((num, b_section, "***" if leaks else b_line))

        if missing:
            for m in missing:
                missing_reports.append((num, m))
            continue

        if num in duplicate_owner:
            missing_reports.append((num, f"负责重复 #{duplicate_owner[num]}"))
            continue

        if num in running_issue_nums:
            # Already running, cannot be started again
            continue

        # Check dependencies: all dependencies must be CLOSED; each unclosed one is reported
        reasons = parse_order_reasons(body)
        deps_satisfied = True
        for dep_num in deps or []:
            dep_iss = get_issue(dep_num)
            if not dep_iss or dep_iss.get("state", "OPEN").upper() != "CLOSED":
                deps_satisfied = False
                dep_waits.append(
                    (num, dep_num, reasons.get(dep_num, WAIT_REASON_MISSING))
                )

        if not deps_satisfied:
            continue

        eligible_candidates.append(cand)
        candidate_files[num] = {
            f for f in (wfiles or []) if not is_ignored_overlap_path(f)
        }
        candidate_code[num] = {f for f in candidate_files[num] if is_code_path(f)}
        candidate_risk[num] = risk_tier(body)
        candidate_bodies[num] = body
        if num not in review_skip and needs_approach_review(cand, body, wfiles, reviewed):
            review_needed.add(num)

    # Now check overlap:
    # 1. Between running tickets and candidate tickets
    # 2. Between candidate tickets
    overlaps: list[tuple[int, int, str]] = []
    merges: list[tuple[int, int, str]] = []
    orders: list[tuple[int, int]] = []
    blocked_candidates: set[int] = set()

    # Overlap with running tickets
    for r_num, r_set in sorted(running_files.items()):
        for cand in eligible_candidates:
            c_num = cand["number"]
            common = sorted(r_set & candidate_files[c_num])
            if common:
                # Low and normal risk overlap is not blocked here: the lane check
                # below decides for code files. High risk or unreadable risk
                # blocks as before.
                if not (
                    is_soft_risk(running_risk.get(r_num))
                    and is_soft_risk(candidate_risk[c_num])
                ):
                    blocked_candidates.add(c_num)
                orders.append((r_num, c_num))
                for f in common:
                    overlaps.append((r_num, c_num, f))

    # Overlap between candidate tickets (smaller number first)
    for i in range(len(eligible_candidates)):
        c1 = eligible_candidates[i]
        c1_num = c1["number"]
        for j in range(i + 1, len(eligible_candidates)):
            c2 = eligible_candidates[j]
            c2_num = c2["number"]
            common = sorted(candidate_files[c1_num] & candidate_files[c2_num])
            if common:
                # c1_num < c2_num -> c1 before c2, c2 blocked unless both are soft risk
                if not (
                    is_soft_risk(candidate_risk[c1_num])
                    and is_soft_risk(candidate_risk[c2_num])
                ):
                    blocked_candidates.add(c2_num)
                orders.append((c1_num, c2_num))
                for f in common:
                    overlaps.append((c1_num, c2_num, f))
                    if (
                        c1_num not in running_issue_nums
                        and c2_num not in running_issue_nums
                        and c1_num not in relay_issue_nums
                        and c2_num not in relay_issue_nums
                    ):
                        merges.append((c1_num, c2_num, f))

    # Lane: a low or normal risk ticket that writes a code file held by a ticket in
    # flight, or by an earlier candidate that is not held, waits behind it, unless
    # either body's 可并行 names the other. Markdown-only overlap holds no lane.
    # Holders are visited in number order, so the smaller number goes first.
    lane_holders: list[tuple[int, set[str], str | None, str]] = []
    for r_num in sorted(running_files):
        code = {f for f in running_files[r_num] if is_code_path(f)}
        if code:
            lane_holders.append(
                (r_num, code, running_risk.get(r_num), running_bodies[r_num])
            )
    lane_waits: dict[tuple[int, int], str] = {}
    for cand in eligible_candidates:
        c_num = cand["number"]
        if c_num in blocked_candidates:
            continue
        held = False
        for h_num, h_code, h_risk, h_body in lane_holders:
            shared = sorted(h_code & candidate_code[c_num])
            if not shared:
                continue
            if not (is_soft_risk(h_risk) and is_soft_risk(candidate_risk[c_num])):
                continue
            if c_num in parallel_partners(h_body) or h_num in parallel_partners(
                candidate_bodies[c_num]
            ):
                continue
            lane_waits[(c_num, h_num)] = shared[0]
            held = True
        if not held:
            lane_holders.append(
                (c_num, candidate_code[c_num], candidate_risk[c_num], candidate_bodies[c_num])
            )

    # Startable tickets
    startable: list[int] = [
        cand["number"]
        for cand in eligible_candidates
        if cand["number"] not in blocked_candidates
        and cand["number"] not in {w for w, _ in lane_waits}
        and cand["number"] not in review_needed
    ]

    # Write gate-last.json snapshot if full run (not filtered by --issue)
    if target_numbers is None and coord_dir:
        payload = build_gate_last_payload(
            repo=repo,
            running=sorted(running_issue_nums),
            startable=sorted(startable),
            review_needed=sorted(review_needed),
            dep_waits=dep_waits,
            lane_waits=lane_waits,
            missing_reports=missing_reports,
        )
        write_json_atomically(os.path.join(coord_dir, GATE_LAST_FILE), payload)

    if args.check is not None:
        check_num = args.check
        if check_num in running_issue_nums:
            print(f"running: #{check_num}")
            return 3
        if not is_check_ready:
            print(f"not-ready: #{check_num}")
            return 3
        if check_num in startable:
            print(f"startable: #{check_num}")
            return 0

        lines: list[str] = []
        for w_num, dep_num, reason in dep_waits:
            if w_num == check_num:
                lines.append(f"wait: #{w_num} 等 #{dep_num} 合入：{reason}")
        for (w_num, h_num), w_path in sorted(lane_waits.items()):
            if w_num == check_num:
                lines.append(f"wait: #{w_num} 同车道 #{h_num} {w_path}")
        if check_num in review_needed:
            lines.append(f"review-needed: #{check_num} 做法复核")
        for m_num, m_section in sorted(missing_reports):
            if m_num == check_num:
                lines.append(f"missing: #{m_num} {m_section}")
        for b_num, b_section, b_line in bad_reports:
            if b_num == check_num:
                shown = b_line[:BAD_LINE_TEXT_MAX]
                lines.append(
                    f"bad-line: #{b_num} {b_section} 「{shown}」 应为 {BAD_LINE_EXPECTED[b_section]}"
                )
        for first, second in sorted(orders):
            if second == check_num and check_num in blocked_candidates:
                lines.append(f"order: #{first} before #{second}")

        for line in dict.fromkeys(lines):
            print(line)
        return 3

    # Print results in order: overlap -> merge -> order -> startable -> missing
    # Deduplicate and sort
    seen_overlaps: set[tuple[int, int, str]] = set()
    for first, second, fpath in sorted(overlaps):
        key = (first, second, fpath)
        if key not in seen_overlaps:
            seen_overlaps.add(key)
            print(f"overlap: #{first} #{second} {fpath}")

    seen_merges: set[tuple[int, int, str]] = set()
    for first, second, fpath in sorted(merges):
        key = (first, second, fpath)
        if key not in seen_merges:
            seen_merges.add(key)
            print(f"merge: #{first} #{second} {fpath}")

    seen_orders: set[tuple[int, int]] = set()
    for first, second in sorted(orders):
        key = (first, second)
        if key not in seen_orders:
            seen_orders.add(key)
            print(f"order: #{first} before #{second}")

    for w_num, dep_num, reason in dep_waits:
        print(f"wait: #{w_num} 等 #{dep_num} 合入：{reason}")

    for (w_num, h_num), w_path in sorted(lane_waits.items()):
        print(f"wait: #{w_num} 同车道 #{h_num} {w_path}")

    for s_num in sorted(startable):
        print(f"startable: #{s_num}")

    for r_num in sorted(review_needed):
        print(f"review-needed: #{r_num} 做法复核")

    for m_num, m_section in sorted(missing_reports):
        print(f"missing: #{m_num} {m_section}")

    # Candidates were visited in issue order and lines in file order, so this
    # keeps the report in that order instead of sorting the text.
    for b_num, b_section, b_line in bad_reports:
        shown = b_line[:BAD_LINE_TEXT_MAX]
        print(
            f"bad-line: #{b_num} {b_section} 「{shown}」 应为 {BAD_LINE_EXPECTED[b_section]}"
        )

    seen_risks: set[tuple[int, str]] = set()
    for r_num, r_path in sorted(risk_reports):
        key = (r_num, r_path)
        if key not in seen_risks:
            seen_risks.add(key)
            print(f"risk: #{r_num} low but writes code {r_path}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
