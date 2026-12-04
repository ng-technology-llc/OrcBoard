#!/usr/bin/env python3
"""Record lead review verdicts, update failure causes, and generate weekly reports."""
from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import _product  # noqa: E402
from orc.base import github  # noqa: E402


def get_state_dir() -> Path:
    env_dir = os.environ.get("LEAD_STATE_DIR")
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".local" / "state" / "lead"


def get_stats_file() -> Path:
    return get_state_dir() / "review-stats.jsonl"


def ensure_state_dir(state_dir: Path) -> None:
    state_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(state_dir, 0o700)
    except OSError:
        pass


def append_stat_record(record: dict[str, Any]) -> None:
    state_dir = get_state_dir()
    ensure_state_dir(state_dir)
    stats_file = get_stats_file()

    line = json.dumps(record, ensure_ascii=False) + "\n"
    fd = os.open(stats_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        with open(fd, "w", encoding="utf-8") as f:
            f.write(line)
    finally:
        try:
            os.chmod(stats_file, 0o600)
        except OSError:
            pass


def load_stat_records() -> list[dict[str, Any]]:
    stats_file = get_stats_file()
    if not stats_file.is_file():
        return []
    records: list[dict[str, Any]] = []
    with open(stats_file, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
                if isinstance(data, dict):
                    records.append(data)
            except json.JSONDecodeError:
                continue
    return records


def parse_issue_number(val: Any) -> int:
    if isinstance(val, int):
        return val
    text = str(val).strip().lstrip("#")
    try:
        return int(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid issue number: {val!r}") from exc


def parse_since(
    since_str: str | None,
    now: datetime | None = None,
) -> datetime | None:
    if not since_str:
        return None
    val = since_str.strip().lower()
    if val in {"all", "none", "off", "0", ""}:
        return None

    now = now or datetime.now(timezone.utc)
    match = re.fullmatch(r"(\d+)([dhwm])", val)
    if match:
        count = int(match.group(1))
        unit = match.group(2)
        if unit == "d":
            return now - timedelta(days=count)
        elif unit == "h":
            return now - timedelta(hours=count)
        elif unit == "w":
            return now - timedelta(weeks=count)
        elif unit == "m":
            return now - timedelta(minutes=count)

    # Try ISO date or datetime
    try:
        dt = datetime.fromisoformat(since_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError as exc:
        raise ValueError(f"unrecognized --since format: {since_str!r}") from exc


def cmd_record(args: argparse.Namespace) -> int:
    ts = getattr(args, "timestamp", None)
    if not ts:
        ts = datetime.now(timezone.utc).isoformat()

    fail_categories = None
    raw_cats = getattr(args, "fail_categories", None)
    if raw_cats:
        cats = []
        for part in str(raw_cats).split(","):
            part = part.strip()
            if part.isdigit():
                cats.append(int(part))
        if cats:
            fail_categories = cats

    record = {
        "timestamp": ts,
        "project": args.project,
        "issue": parse_issue_number(args.issue),
        "round": args.round,
        "verdict": args.verdict,
        "impl_agent": args.impl_agent,
        "impl_account": args.impl_account,
        "impl_model": args.impl_model,
        "review_model": args.review_model,
        "risk": args.risk,
        "cause": args.cause,
        "fail_categories": fail_categories,
        "same_model": bool(args.same_model),
    }
    # Effort is optional (#835): a record without it keeps the legacy keys only.
    if getattr(args, "impl_effort", None):
        record["impl_effort"] = args.impl_effort
    if getattr(args, "review_effort", None):
        record["review_effort"] = args.review_effort
    append_stat_record(record)
    return 0


class StageMinutes(dict):
    ALIASES = {
        "实现": "implement",
        "审查": "review",
        "合入后检查": "post_merge_check",
        "干等": "waiting",
    }

    def __getitem__(self, key: str) -> Any:
        return super().__getitem__(self.ALIASES.get(key, key))

    def get(self, key: str, default: Any = None) -> Any:
        return super().get(self.ALIASES.get(key, key), default)

    def __contains__(self, key: object) -> bool:
        if isinstance(key, str) and key in self.ALIASES:
            return True
        return super().__contains__(key)


def calc_stage_minutes(
    stage_times: dict[str, Any],
    dispatched_at: str | None = None,
    merged_at: str | None = None,
) -> StageMinutes | None:
    if not isinstance(stage_times, dict):
        return None

    # 1. 首次派实现
    t_start_raw = (
        stage_times.get("first_implement_dispatched_at")
        or stage_times.get("first_implement_dispatched")
        or stage_times.get("implement_dispatched_at")
        or dispatched_at
    )
    t_start = parse_timestamp(t_start_raw)
    if t_start is None:
        return None

    # 2. 首次派评审
    rev_raw = (
        stage_times.get("first_review_dispatched_at")
        or stage_times.get("first_review_dispatched")
    )
    if not rev_raw:
        rev_dispatches = stage_times.get("review_dispatches") or stage_times.get("review_dispatched_at")
        if isinstance(rev_dispatches, list) and rev_dispatches:
            rev_raw = rev_dispatches[0]
        elif isinstance(rev_dispatches, str):
            rev_raw = rev_dispatches
    t_first_review = parse_timestamp(rev_raw)
    if t_first_review is None:
        return None

    # 3. 合并
    t_merged_raw = (
        stage_times.get("merged_at")
        or stage_times.get("merged")
        or merged_at
    )
    t_merged = parse_timestamp(t_merged_raw)
    if t_merged is None:
        return None

    # 4. 合入后检查结束
    t_check_raw = (
        stage_times.get("post_merge_check_ended_at")
        or stage_times.get("post_merge_check_ended")
        or stage_times.get("check_ended_at")
    )
    t_check_end = parse_timestamp(t_check_raw)
    if t_check_end is None:
        return None

    if t_start > t_first_review or t_first_review > t_merged or t_merged > t_check_end:
        return None

    # Collect wait intervals: wakes and waiting_main_red
    raw_intervals: list[tuple[datetime, datetime]] = []
    for w in stage_times.get("wakes", []):
        if isinstance(w, dict):
            w_start = parse_timestamp(w.get("woken_at"))
            w_end = parse_timestamp(w.get("resumed_at"))
            if w_start and w_end and w_end >= w_start:
                raw_intervals.append((w_start, w_end))
        elif isinstance(w, (list, tuple)) and len(w) == 2:
            w_start = parse_timestamp(w[0])
            w_end = parse_timestamp(w[1])
            if w_start and w_end and w_end >= w_start:
                raw_intervals.append((w_start, w_end))

    for mr in stage_times.get("waiting_main_red", []):
        if isinstance(mr, dict):
            mr_start = parse_timestamp(mr.get("entered_at"))
            mr_end = parse_timestamp(mr.get("left_at"))
            if mr_start and mr_end and mr_end >= mr_start:
                raw_intervals.append((mr_start, mr_end))
        elif isinstance(mr, (list, tuple)) and len(mr) == 2:
            mr_start = parse_timestamp(mr[0])
            mr_end = parse_timestamp(mr[1])
            if mr_start and mr_end and mr_end >= mr_start:
                raw_intervals.append((mr_start, mr_end))

    # Merge overlapping intervals
    merged_intervals: list[tuple[datetime, datetime]] = []
    if raw_intervals:
        sorted_intervals = sorted(raw_intervals, key=lambda x: x[0])
        merged_intervals.append(sorted_intervals[0])
        for cur_start, cur_end in sorted_intervals[1:]:
            prev_start, prev_end = merged_intervals[-1]
            if cur_start <= prev_end:
                merged_intervals[-1] = (prev_start, max(prev_end, cur_end))
            else:
                merged_intervals.append((cur_start, cur_end))

    def overlap(s1: datetime, e1: datetime, s2: datetime, e2: datetime) -> float:
        start = max(s1, s2)
        end = min(e1, e2)
        return max(0.0, (end - start).total_seconds())

    wait_impl_sec = sum(overlap(ws, we, t_start, t_first_review) for ws, we in merged_intervals)
    wait_review_sec = sum(overlap(ws, we, t_first_review, t_merged) for ws, we in merged_intervals)
    wait_check_sec = sum(overlap(ws, we, t_merged, t_check_end) for ws, we in merged_intervals)
    total_wait_sec = wait_impl_sec + wait_review_sec + wait_check_sec

    total_impl_sec = (t_first_review - t_start).total_seconds()
    active_impl_sec = max(0.0, total_impl_sec - wait_impl_sec)

    total_review_sec = (t_merged - t_first_review).total_seconds()
    active_review_sec = max(0.0, total_review_sec - wait_review_sec)

    total_check_sec = (t_check_end - t_merged).total_seconds()
    active_check_sec = max(0.0, total_check_sec - wait_check_sec)

    total_duration_sec = (t_check_end - t_start).total_seconds()

    impl_min = round(active_impl_sec / 60.0, 1)
    review_min = round(active_review_sec / 60.0, 1)
    check_min = round(active_check_sec / 60.0, 1)
    wait_min = round(total_wait_sec / 60.0, 1)
    total_min = round(total_duration_sec / 60.0, 1)

    diff = round(total_min - (impl_min + review_min + check_min + wait_min), 1)
    if diff != 0.0:
        review_min = round(review_min + diff, 1)

    return StageMinutes({
        "implement": impl_min,
        "review": review_min,
        "post_merge_check": check_min,
        "waiting": wait_min,
    })


def cmd_record_delivery(args: argparse.Namespace) -> int:
    merged_at = getattr(args, "merged_at", None) or datetime.now(timezone.utc).isoformat()
    record = {
        "kind": "delivery",
        "timestamp": getattr(args, "timestamp", None) or merged_at,
        "project": args.project,
        "issue": parse_issue_number(args.issue),
        "dispatched_at": getattr(args, "dispatched_at", None),
        "merged_at": merged_at,
        "risk": args.risk,
    }

    raw_stage_times = getattr(args, "stage_times", None)
    stage_times: dict[str, Any] | None = None
    if raw_stage_times:
        if isinstance(raw_stage_times, dict):
            stage_times = raw_stage_times
        elif isinstance(raw_stage_times, str):
            try:
                p = Path(raw_stage_times)
                if p.is_file():
                    try:
                        stage_times = json.loads(p.read_text(encoding="utf-8"))
                    except Exception:
                        pass
            except OSError:
                pass
            if stage_times is None:
                try:
                    stage_times = json.loads(raw_stage_times)
                except Exception:
                    pass

    if stage_times:
        record["stage_times"] = stage_times
        stage_minutes = calc_stage_minutes(
            stage_times,
            dispatched_at=record.get("dispatched_at"),
            merged_at=record.get("merged_at"),
        )
        if stage_minutes is not None:
            record["stage_minutes"] = dict(stage_minutes)

    append_stat_record(record)
    return 0


def cmd_record_main_red(args: argparse.Namespace) -> int:
    record = {
        "kind": "main-red",
        "timestamp": getattr(args, "timestamp", None)
        or datetime.now(timezone.utc).isoformat(),
        "project": args.project,
        "issue": parse_issue_number(args.issue),
        "sha": args.sha,
    }
    if getattr(args, "failure", None):
        record["failure"] = args.failure
    append_stat_record(record)
    return 0


def cmd_record_deploy_failed(args: argparse.Namespace) -> int:
    record = {
        "kind": "deploy-failed",
        "timestamp": getattr(args, "timestamp", None)
        or datetime.now(timezone.utc).isoformat(),
        "project": args.project,
        "issue": parse_issue_number(args.issue),
        "sha": args.sha,
        "failure": args.failure,
    }
    append_stat_record(record)
    return 0


TEST_DEFECT_TYPES = ("漏报", "误报", "不稳")
MAX_TEST_RULES = 12
TEST_RULE_TAIL = "先看能不能做成自动检查，做不成再改规矩和写测试的任务书"
TEST_RULES_PATH = Path(__file__).resolve().parents[1] / "TEST-RULES.md"
RE_TEST_DEFECT_PREFIX = re.compile(r"^(?:[-*•]\s+)?测试问题[：:]\s*(.*)$")


def load_valid_rule_numbers(rules_path: Path = TEST_RULES_PATH) -> set[int]:
    """Read rule numbers under `## 规矩` in TEST-RULES.md; fall back to 1..12."""
    if rules_path.is_file():
        in_rules = False
        fence: str | None = None
        numbers: set[int] = set()
        for raw_line in rules_path.read_text(encoding="utf-8").splitlines():
            stripped = raw_line.strip()
            if fence is not None:
                if stripped.startswith(fence) and not stripped.strip(fence[0]):
                    fence = None
                continue
            fence_match = re.match(r" {0,3}(`{3,}|~{3,})", raw_line)
            if fence_match:
                fence = fence_match.group(1)
                continue
            if re.match(r"#{1,2} ", raw_line):
                if in_rules:
                    break
                in_rules = raw_line.startswith("## ") and raw_line[3:].strip() == "规矩"
                continue
            if in_rules:
                item_match = re.match(r"(\d+)[.)][ \t]+\S", raw_line)
                if item_match:
                    numbers.add(int(item_match.group(1)))
        if numbers:
            return numbers
    return set(range(1, MAX_TEST_RULES + 1))


def is_valid_test_file_path(test_file: str) -> bool:
    return bool(
        test_file
        and not test_file.startswith("-")
        and not (test_file.startswith("<") and test_file.endswith(">"))
        and ("/" in test_file or "." in test_file)
    )


def parse_test_cause(
    value: str,
    *,
    allow_max_range: bool = False,
    valid_rules: set[int] | None = None,
) -> str:
    text = str(value).strip()
    if text == "没管到":
        return text
    match = re.fullmatch(r"第([1-9]\d*)条", text)
    if not match:
        raise argparse.ArgumentTypeError(
            f"invalid cause {value!r}; expected 第N条 or 没管到"
        )
    rule_num = int(match.group(1))
    allowed = valid_rules if valid_rules is not None else load_valid_rule_numbers()
    if allow_max_range:
        allowed = allowed | set(range(1, MAX_TEST_RULES + 1))
    if rule_num not in allowed:
        raise argparse.ArgumentTypeError(
            f"invalid rule number in {value!r}; expected one of {sorted(allowed)}"
        )
    return text


def parse_test_defect_line(
    line: str,
    valid_rules: set[int] | None = None,
) -> tuple[str, str, str] | None:
    """Parse `测试问题：<path> <漏报|误报|不稳> <第N条|没管到>` or return None."""
    match = RE_TEST_DEFECT_PREFIX.match(line.strip())
    if not match:
        return None
    parts = match.group(1).strip().split()
    if len(parts) != 3:
        return None
    test_file, defect_type, raw_cause = parts
    test_file = test_file.strip("`")
    if not is_valid_test_file_path(test_file) or defect_type not in TEST_DEFECT_TYPES:
        return None
    try:
        cause = parse_test_cause(raw_cause, valid_rules=valid_rules)
    except argparse.ArgumentTypeError:
        return None
    return (test_file, defect_type, cause)


def cmd_record_test_defect(args: argparse.Namespace) -> int:
    test_file = args.test_file.strip()
    if not is_valid_test_file_path(test_file):
        print(f"error: invalid --test-file: {args.test_file!r}", file=sys.stderr)
        return 2
    record = {
        "kind": "test-defect",
        "timestamp": getattr(args, "timestamp", None)
        or datetime.now(timezone.utc).isoformat(),
        "project": args.project,
        "issue": parse_issue_number(args.issue),
        "test_file": test_file,
        "defect_type": args.type,
        "cause": args.cause,
    }
    append_stat_record(record)
    return 0


def cmd_close_test_cause(args: argparse.Namespace) -> int:
    what = (args.what or "").strip()
    if not what:
        print("error: --what must not be empty", file=sys.stderr)
        return 2
    why = (args.why_not_check or "").strip()
    if args.how == "改规矩" and not why:
        print(
            "error: --why-not-check is required when --how 改规矩",
            file=sys.stderr,
        )
        return 2
    record: dict[str, Any] = {
        "kind": "test-cause-closed",
        "timestamp": getattr(args, "timestamp", None)
        or datetime.now(timezone.utc).isoformat(),
        "cause": args.cause,
        "how": args.how,
        "what": what,
    }
    if why:
        record["why_not_check"] = why
    append_stat_record(record)
    return 0


def cmd_set_cause(args: argparse.Namespace) -> int:
    target_issue = parse_issue_number(args.issue)
    target_round = args.round
    target_cause = args.cause
    target_project = getattr(args, "project", None)

    stats_file = get_stats_file()
    if not stats_file.is_file():
        print(f"review-stats file not found: {stats_file}", file=sys.stderr)
        return 1

    records = load_stat_records()
    matched = False
    for r in records:
        r_issue = parse_issue_number(r.get("issue", -1))
        r_round = r.get("round")
        r_project = r.get("project")
        if r_issue == target_issue and r_round == target_round:
            if target_project is None or r_project == target_project:
                r["cause"] = target_cause
                matched = True

    if not matched:
        print(
            f"record not found for issue {args.issue} round {args.round}",
            file=sys.stderr,
        )
        return 1

    state_dir = get_state_dir()
    temp_file = stats_file.with_suffix(".tmp")
    fd = os.open(temp_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with open(fd, "w", encoding="utf-8") as f:
            for r in records:
                f.write(json.dumps(r, ensure_ascii=False) + "\n")
    finally:
        try:
            os.chmod(temp_file, 0o600)
        except OSError:
            pass

    os.replace(temp_file, stats_file)
    try:
        os.chmod(stats_file, 0o600)
    except OSError:
        pass
    return 0


def parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        timestamp = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    return timestamp


def filter_since(
    records: list[dict[str, Any]],
    cutoff: datetime | None,
) -> list[dict[str, Any]]:
    if cutoff is None:
        return records
    filtered: list[dict[str, Any]] = []
    for record in records:
        timestamp = parse_timestamp(record.get("timestamp"))
        if timestamp is not None and timestamp < cutoff:
            continue
        filtered.append(record)
    return filtered


def filter_window(
    records: list[dict[str, Any]],
    start: datetime | None,
    end: datetime,
) -> list[dict[str, Any]]:
    filtered: list[dict[str, Any]] = []
    for record in records:
        timestamp = parse_timestamp(record.get("timestamp"))
        if timestamp is None:
            filtered.append(record)
            continue
        if start is not None and timestamp < start:
            continue
        if timestamp >= end:
            continue
        filtered.append(record)
    return filtered


def is_review_record(record: dict[str, Any]) -> bool:
    return "kind" not in record or record.get("kind") == "review"


def extract_fail_categories(record: dict[str, Any]) -> list[int]:
    raw = record.get("fail_categories")
    if not raw:
        return []
    if isinstance(raw, str):
        return [int(p.strip()) for p in raw.split(",") if p.strip().isdigit()]
    if isinstance(raw, (list, tuple)):
        res = []
        for item in raw:
            try:
                res.append(int(item))
            except (ValueError, TypeError):
                continue
        return res
    return []


def format_fail_distribution(cat_counts: dict[int, int], unmarked: int) -> str:
    total = sum(cat_counts.values()) + unmarked
    if total == 0:
        return "-"
    parts = []
    for c in (1, 2, 3, 4, 5, 6):
        if cat_counts.get(c, 0) > 0:
            parts.append(f"{c}: {cat_counts[c]}")
    if unmarked > 0:
        parts.append(f"未标: {unmarked}")
    return ", ".join(parts) if parts else "-"


def summarize_review_records(
    records: list[dict[str, Any]],
    group_by: str = "impl_model",
    with_effort: bool = False,
) -> dict[tuple[str, str], dict[str, Any]]:
    review_records = [record for record in records if is_review_record(record)]

    # Group by (model, risk); with_effort (#835) makes the model part "<model>@<effort>".
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in review_records:
        if group_by == "review_model":
            model = r.get("review_model") or r.get("review-model") or "unknown"
            effort_key = "review_effort"
        else:
            model = r.get("impl_model") or r.get("impl-model") or "unknown"
            effort_key = "impl_effort"
        if with_effort:
            model = f"{model}@{r.get(effort_key) or 'default'}"
        risk = r.get("risk") or "normal"
        key = (model, risk)
        groups.setdefault(key, []).append(r)

    summaries: dict[tuple[str, str], dict[str, Any]] = {}
    for key, recs in groups.items():
        model, risk = key

        # Group by ticket: (project, issue)
        ticket_map: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for r in recs:
            proj = r.get("project", "")
            issue = parse_issue_number(r.get("issue", 0))
            ticket_map.setdefault((proj, issue), []).append(r)

        ticket_count = 0
        first_pass_count = 0
        total_rounds = 0
        cat_counts: dict[int, int] = {1: 0, 2: 0, 3: 0, 4: 0, 5: 0, 6: 0}
        unmarked = 0

        for t_recs in ticket_map.values():
            t_recs_sorted = sorted(t_recs, key=lambda x: x.get("round", 1))

            if group_by == "impl_model":
                valid_recs = [
                    r for r in t_recs_sorted
                    if not (
                        r.get("verdict") == "FAIL"
                        and r.get("cause") in {"ticket", "preexisting", "reviewer"}
                    )
                ]
            else:
                valid_recs = t_recs_sorted

            if not valid_recs:
                continue

            ticket_count += 1
            if valid_recs[0].get("verdict") == "PASS":
                first_pass_count += 1
            total_rounds += len(valid_recs)

            if group_by == "review_model":
                for r in valid_recs:
                    if r.get("verdict") == "FAIL":
                        cats = extract_fail_categories(r)
                        if cats:
                            for c in cats:
                                if c in cat_counts:
                                    cat_counts[c] += 1
                                else:
                                    cat_counts[c] = cat_counts.get(c, 0) + 1
                        else:
                            unmarked += 1

        if ticket_count == 0:
            continue

        summaries[key] = {
            "model": model,
            "risk": risk,
            "ticket_count": ticket_count,
            "first_pass_count": first_pass_count,
            "total_rounds": total_rounds,
            "fail_categories": cat_counts,
            "unmarked": unmarked,
        }
    return summaries


def sort_review_keys(
    keys: list[tuple[str, str]] | set[tuple[str, str]],
) -> list[tuple[str, str]]:
    risk_rank = {"low": 0, "normal": 1, "high": 2}

    def sort_key(k: tuple[str, str]) -> tuple[str, int]:
        model, risk = k
        return (model, risk_rank.get(risk, len(risk_rank)))

    return sorted(keys, key=sort_key)


def compare_cell(
    current: dict[str, Any] | None,
    previous: dict[str, Any] | None,
    render: Any,
    *,
    empty: str = "-",
) -> str:
    current_value = (
        render(current) if current is not None and current["ticket_count"] > 0 else empty
    )
    previous_value = (
        render(previous) if previous is not None and previous["ticket_count"] > 0 else empty
    )
    return f"{current_value} / {previous_value}"


def duration_values(records: list[dict[str, Any]]) -> list[float]:
    durations: list[float] = []
    for record in records:
        if record.get("kind") != "delivery":
            continue
        dispatched = parse_timestamp(record.get("dispatched_at"))
        merged = parse_timestamp(record.get("merged_at"))
        if dispatched is None or merged is None or merged < dispatched:
            continue
        durations.append((merged - dispatched).total_seconds())
    return durations


def format_seconds(seconds: float) -> str:
    if seconds.is_integer():
        return f"{int(seconds)}s"
    return f"{seconds:.1f}s"


def format_minutes(minutes: float) -> str:
    if minutes.is_integer():
        return f"{int(minutes)}m"
    return f"{minutes:.1f}m"


def extract_stage_minutes(record: dict[str, Any]) -> dict[str, float] | None:
    if record.get("kind") != "delivery":
        return None
    sm = record.get("stage_minutes")
    if isinstance(sm, dict) and all(
        k in sm for k in ("implement", "review", "post_merge_check", "waiting")
    ):
        return {
            k: float(sm[k])
            for k in ("implement", "review", "post_merge_check", "waiting")
        }
    st = record.get("stage_times")
    if isinstance(st, dict):
        calc = calc_stage_minutes(
            st,
            dispatched_at=record.get("dispatched_at"),
            merged_at=record.get("merged_at"),
        )
        if calc is not None:
            return dict(calc)
    return None


def render_stage_table(
    current_records: list[dict[str, Any]],
    previous_records: list[dict[str, Any]],
    *,
    compared: bool,
) -> str | None:
    current_stages = [
        sm for r in current_records if (sm := extract_stage_minutes(r)) is not None
    ]
    previous_stages = (
        [sm for r in previous_records if (sm := extract_stage_minutes(r)) is not None]
        if compared
        else []
    )

    if not current_stages and not previous_stages:
        return None

    stages_meta = [
        ("implement", "实现"),
        ("review", "审查"),
        ("post_merge_check", "合入后检查"),
        ("waiting", "干等"),
    ]

    headers = ["阶段", "中位数", "合计"]
    rows: list[list[str]] = []

    for key, label in stages_meta:
        cur_vals = [s[key] for s in current_stages]
        prev_vals = [s[key] for s in previous_stages]

        if compared:
            cur_med = (
                format_minutes(statistics.median(cur_vals)) if cur_vals else "-"
            )
            prev_med = (
                format_minutes(statistics.median(prev_vals)) if prev_vals else "-"
            )
            cur_tot = format_minutes(sum(cur_vals)) if cur_vals else "-"
            prev_tot = format_minutes(sum(prev_vals)) if prev_vals else "-"
            rows.append([label, f"{cur_med} / {prev_med}", f"{cur_tot} / {prev_tot}"])
        else:
            cur_med = (
                format_minutes(statistics.median(cur_vals)) if cur_vals else "-"
            )
            cur_tot = format_minutes(sum(cur_vals)) if cur_vals else "-"
            rows.append([label, cur_med, cur_tot])

    col_widths = [len(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            col_widths[idx] = max(col_widths[idx], len(cell))

    def format_row(cols: list[str]) -> str:
        parts = [f" {cols[i].ljust(col_widths[i])} " for i in range(len(cols))]
        return f"|{'|'.join(parts)}|"

    lines: list[str] = []
    lines.append(format_row(headers))
    sep_cols = ["-" * (col_widths[i] + 2) for i in range(len(headers))]
    lines.append(f"|{'|'.join(sep_cols)}|")
    for r in rows:
        lines.append(format_row(r))

    return "\n".join(lines)


def duration_summary(records: list[dict[str, Any]]) -> str:
    durations = duration_values(records)
    if not durations:
        return "- / -"
    median = statistics.median(durations)
    return f"{format_seconds(median)} / {format_seconds(max(durations))}"


def incident_keys(records: list[dict[str, Any]], kind: str) -> set[tuple[str, str]]:
    """One (project, sha) per incident: a sha red in one project is one incident there."""
    return {
        (str(record.get("project") or ""), str(record.get("sha") or ""))
        for record in records
        if record.get("kind") == kind
    }


def main_red_count(records: list[dict[str, Any]]) -> int:
    return len(incident_keys(records, "main-red"))


def deploy_failed_count(records: list[dict[str, Any]]) -> int:
    return len(incident_keys(records, "deploy-failed"))


def has_delivery_event(records: list[dict[str, Any]]) -> bool:
    return any(
        record.get("kind") in {"delivery", "main-red", "deploy-failed"}
        for record in records
    )


def cmd_main_red(args: argparse.Namespace) -> int:
    """Print one line per main-red incident of a project, oldest first, then the total."""
    try:
        cutoff = parse_since(args.since)
    except ValueError as exc:
        print(f"error parsing --since: {exc}", file=sys.stderr)
        return 1

    records = [
        record
        for record in filter_since(load_stat_records(), cutoff)
        if record.get("kind") == "main-red" and record.get("project") == args.project
    ]
    records.sort(key=lambda record: parse_timestamp(record.get("timestamp")) or datetime.min.replace(tzinfo=timezone.utc))

    incidents: dict[str, dict[str, Any]] = {}
    for record in records:
        sha = str(record.get("sha") or "")
        incident = incidents.setdefault(sha, {"first": record.get("timestamp"), "issues": [], "failure": None})
        issue = record.get("issue")
        if issue is not None and issue not in incident["issues"]:
            incident["issues"].append(issue)
        if incident["failure"] is None and record.get("failure"):
            incident["failure"] = record["failure"]

    for sha, incident in incidents.items():
        first = parse_timestamp(incident["first"])
        when = first.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if first else "-"
        issues = "#" + ",".join(str(issue) for issue in incident["issues"]) if incident["issues"] else "-"
        print(f"{when} {sha[:12]} {issues} {incident['failure'] or '-'}")
    print(f"total {len(incidents)}")
    return 0


def render_review_table(
    current_summaries: dict[tuple[str, str], dict[str, Any]],
    previous_summaries: dict[tuple[str, str], dict[str, Any]],
    *,
    table_type: str,
    compared: bool,
) -> str:
    if table_type == "review":
        headers = ["评审模型", "风险档", "单数", "首轮 PASS 数", "首过率", "平均轮数", "FAIL 类别分布 1–6 与未标"]
    else:
        headers = ["实现者模型", "风险档", "单数", "首轮 PASS 数", "首过率", "平均轮数", "备注"]

    rows: list[list[str]] = []
    all_keys = set(current_summaries) | set(previous_summaries)
    for key in sort_review_keys(all_keys):
        model, risk = key
        current = current_summaries.get(key)
        previous = previous_summaries.get(key)
        if compared:
            def rate(summary: dict[str, Any]) -> str:
                return (
                    f"{summary['first_pass_count'] / summary['ticket_count'] * 100.0:.1f}%"
                )

            def average(summary: dict[str, Any]) -> str:
                return f"{summary['total_rounds'] / summary['ticket_count']:.2f}"

            def note(summary: dict[str, Any]) -> str:
                return (
                    "样本不足，不下结论"
                    if summary["ticket_count"] < 10
                    else "-"
                )

            if table_type == "review":
                rows.append([
                    model,
                    risk,
                    compare_cell(current, previous, lambda s: str(s["ticket_count"])),
                    compare_cell(current, previous, lambda s: str(s["first_pass_count"])),
                    compare_cell(current, previous, rate),
                    compare_cell(current, previous, average),
                    compare_cell(
                        current,
                        previous,
                        lambda s: format_fail_distribution(s["fail_categories"], s["unmarked"]),
                    ),
                ])
            else:
                rows.append([
                    model,
                    risk,
                    compare_cell(current, previous, lambda s: str(s["ticket_count"])),
                    compare_cell(current, previous, lambda s: str(s["first_pass_count"])),
                    compare_cell(current, previous, rate),
                    compare_cell(current, previous, average),
                    compare_cell(current, previous, note),
                ])
            continue

        if current is None:
            continue
        ticket_count = current["ticket_count"]
        first_pass_count = current["first_pass_count"]
        total_rounds = current["total_rounds"]
        rate = (first_pass_count / ticket_count) * 100.0
        avg_rounds = total_rounds / ticket_count

        if table_type == "review":
            dist = format_fail_distribution(current["fail_categories"], current["unmarked"])
            rows.append([
                model,
                risk,
                str(ticket_count),
                str(first_pass_count),
                f"{rate:.1f}%",
                f"{avg_rounds:.2f}",
                dist,
            ])
        else:
            note = "样本不足，不下结论" if ticket_count < 10 else ""
            rows.append([
                model,
                risk,
                str(ticket_count),
                str(first_pass_count),
                f"{rate:.1f}%",
                f"{avg_rounds:.2f}",
                note,
            ])

    col_widths = [len(h) for h in headers]
    for row in rows:
        for idx, cell in enumerate(row):
            col_widths[idx] = max(col_widths[idx], len(cell))

    def format_row(cols: list[str]) -> str:
        parts = [f" {cols[i].ljust(col_widths[i])} " for i in range(len(cols))]
        return f"|{'|'.join(parts)}|"

    lines: list[str] = []
    lines.append(format_row(headers))
    sep_cols = ["-" * (col_widths[i] + 2) for i in range(len(headers))]
    lines.append(f"|{'|'.join(sep_cols)}|")
    for r in rows:
        lines.append(format_row(r))

    return "\n".join(lines)


def _cause_sort_key(cause: str) -> tuple[int, int, str]:
    match = re.fullmatch(r"第(\d+)条", cause)
    if match:
        return (0, int(match.group(1)), cause)
    return (1, 0, cause)


def summarize_test_defects(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate unclosed test-defect records per cause in chronological order."""
    relevant: list[tuple[datetime, int, dict[str, Any]]] = []
    epoch_min = datetime.min.replace(tzinfo=timezone.utc)
    for idx, record in enumerate(records):
        if record.get("kind") in {"test-defect", "test-cause-closed"}:
            ts = parse_timestamp(record.get("timestamp")) or epoch_min
            relevant.append((ts, idx, record))
    relevant.sort(key=lambda item: (item[0], item[1]))

    active: dict[str, list[dict[str, Any]]] = {}
    for _, _, record in relevant:
        cause = str(record.get("cause") or "").strip()
        if not cause:
            continue
        if record.get("kind") == "test-cause-closed":
            active.pop(cause, None)
        else:
            active.setdefault(cause, []).append(record)

    entries: list[dict[str, Any]] = []
    for cause, recs in active.items():
        issues: list[int] = []
        for rec in recs:
            try:
                issue_num = parse_issue_number(rec.get("issue"))
            except argparse.ArgumentTypeError:
                continue
            if issue_num not in issues:
                issues.append(issue_num)
        entries.append({"cause": cause, "count": len(recs), "issues": issues})
    entries.sort(key=lambda entry: (-entry["count"], _cause_sort_key(entry["cause"])))
    return entries


def render_test_defects_section(records: list[dict[str, Any]]) -> str | None:
    entries = summarize_test_defects(records)
    if not entries:
        return None
    lines = ["## 测试问题"]
    rule_lines: list[str] = []
    for entry in entries:
        cause = entry["cause"]
        count = entry["count"]
        issues_str = ", ".join(f"#{n}" for n in entry["issues"])
        issue_part = f"（{issues_str}）" if issues_str else ""
        lines.append(f"- {cause}：{count} 次{issue_part}")
        if count >= 2:
            rule_lines.append(
                f"test-rule: {cause} 已出现 {count} 次{issue_part}：{TEST_RULE_TAIL}"
            )
    lines.extend(rule_lines)
    return "\n".join(lines)


def cmd_report(args: argparse.Namespace) -> int:
    now = datetime.now(timezone.utc)
    try:
        cutoff = parse_since(args.since, now=now)
    except ValueError as exc:
        print(f"error parsing --since: {exc}", file=sys.stderr)
        return 1

    raw_records = load_stat_records()
    compared = bool(getattr(args, "compare", False))
    if compared:
        current_records = filter_window(raw_records, cutoff, now)
        if cutoff is None:
            previous_records: list[dict[str, Any]] = []
        else:
            previous_start = cutoff - (now - cutoff)
            previous_records = filter_window(raw_records, previous_start, cutoff)
    else:
        current_records = filter_since(raw_records, cutoff)
        previous_records = []

    by_effort = bool(getattr(args, "by_effort", False))
    current_impl_summaries = summarize_review_records(
        current_records, group_by="impl_model", with_effort=by_effort
    )
    previous_impl_summaries = (
        summarize_review_records(previous_records, group_by="impl_model", with_effort=by_effort)
        if compared else {}
    )
    current_review_summaries = summarize_review_records(
        current_records, group_by="review_model", with_effort=by_effort
    )
    previous_review_summaries = (
        summarize_review_records(previous_records, group_by="review_model", with_effort=by_effort)
        if compared else {}
    )

    impl_table = render_review_table(
        current_impl_summaries,
        previous_impl_summaries,
        table_type="impl",
        compared=compared,
    )
    review_table = render_review_table(
        current_review_summaries,
        previous_review_summaries,
        table_type="review",
        compared=compared,
    )

    lines: list[str] = []
    lines.append(impl_table)
    lines.append("")
    lines.append(review_table)

    if compared:
        lines.append("")
        lines.append(
            "派出到合入时长（中位数 / 最大值，本周 / 上周）: "
            f"{duration_summary(current_records)} / {duration_summary(previous_records)}"
        )
        lines.append(
            "合入后 main 变红次数（本周 / 上周）: "
            f"{main_red_count(current_records)} / "
            f"{main_red_count(previous_records) if has_delivery_event(previous_records) else '-'}"
        )
        lines.append(
            "上线未完成或失败（次，本周 / 上周）: "
            f"{deploy_failed_count(current_records)} / "
            f"{deploy_failed_count(previous_records) if has_delivery_event(previous_records) else '-'}"
        )
        stage_table = render_stage_table(current_records, previous_records, compared=True)
        if stage_table:
            lines.append("")
            lines.append(stage_table)
    elif has_delivery_event(current_records):
        lines.append("")
        lines.append(
            "派出到合入时长（中位数 / 最大值）: "
            f"{duration_summary(current_records)}"
        )
        lines.append(f"合入后 main 变红次数: {main_red_count(current_records)}")
        lines.append(f"上线未完成或失败（次）: {deploy_failed_count(current_records)}")
        stage_table = render_stage_table(current_records, [], compared=False)
        if stage_table:
            lines.append("")
            lines.append(stage_table)

    defect_section = render_test_defects_section(raw_records)
    if defect_section:
        lines.append("")
        lines.append(defect_section)

    lines.append("")
    lines.append("改分工由 Owner 决定。")

    print("\n".join(lines))
    return 0


GH_TIMEOUT_SECONDS = 60
ROUNDS_LIMIT = 1000
ROUNDS_BUCKETS = 3  # 0, 1, 2, and 3-or-more REVIEW FAIL rounds
ROUNDS_HEADER = "口径：开 PR 到合入，不含派出到开 PR"


def count_review_fails(comments: Any) -> int:
    """Count comments whose first non-empty line starts with REVIEW FAIL."""
    count = 0
    for comment in (comments if isinstance(comments, list) else []):
        body = comment.get("body") if isinstance(comment, dict) else None
        if not isinstance(body, str):
            continue
        lines = body.strip().splitlines()
        if lines and lines[0].startswith("REVIEW FAIL"):
            count += 1
    return count


def rounds_failed(reason: str) -> int:
    print(f"failed: {reason}", file=sys.stderr)
    return 1


def fetch_merged_prs(args: argparse.Namespace, now: datetime) -> list[Any] | str:
    """Return the merged PRs gh reports, or a failure reason string."""
    search = f"merged:>={(now - timedelta(days=args.days)).strftime('%Y-%m-%d')}"
    if args.base:
        search += f" base:{args.base}"
    cmd = [
        "pr", "list", "--state", "merged", "--search", search,
        "--json", "number,createdAt,mergedAt,comments", "--limit", str(ROUNDS_LIMIT),
    ]
    if args.repo:
        cmd += ["--repo", args.repo]
    try:
        res = github.call(cmd, timeout=GH_TIMEOUT_SECONDS)
    except github.GitHubError as exc:
        if exc.kind == "missing":
            return "找不到 gh"
        if exc.kind == "timeout":
            return f"gh 超过 {GH_TIMEOUT_SECONDS} 秒未返回"
        return f"无法运行 gh：{exc}"
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip() or f"退出码 {res.returncode}"
        return f"gh pr list 失败：{detail}"
    try:
        prs = json.loads(res.stdout)
    except json.JSONDecodeError:
        return "gh pr list 的输出不是 JSON"
    if not isinstance(prs, list):
        return "gh pr list 的输出不是列表"
    if len(prs) >= ROUNDS_LIMIT:
        return f"结果达到上限 {ROUNDS_LIMIT}，数据不全"
    return prs


def cmd_rounds(args: argparse.Namespace) -> int:
    """Read-only: merge time of PRs grouped by how many REVIEW FAIL rounds they had."""
    if args.days < 1:
        print("error: --days must be at least 1", file=sys.stderr)
        return 1
    now = datetime.now(timezone.utc)
    prs = fetch_merged_prs(args, now)
    if isinstance(prs, str):
        return rounds_failed(prs)

    hours_by_bucket: dict[int, list[float]] = {k: [] for k in range(ROUNDS_BUCKETS + 1)}
    for pr in prs:
        if not isinstance(pr, dict):
            continue
        created = parse_timestamp(pr.get("createdAt"))
        merged = parse_timestamp(pr.get("mergedAt"))
        if created is None or merged is None or merged < created:
            continue
        bucket = min(count_review_fails(pr.get("comments")), ROUNDS_BUCKETS)
        hours_by_bucket[bucket].append((merged - created).total_seconds() / 3600)

    lines = [ROUNDS_HEADER]
    for bucket, hours in hours_by_bucket.items():
        label = f"{bucket} 次退回" if bucket < ROUNDS_BUCKETS else f"{bucket} 次及以上"
        if not hours:
            lines.append(f"{label}：0 个")
            continue
        lines.append(
            f"{label}：{len(hours)} 个，用时中位数 {statistics.median(hours):.1f} 小时，"
            f"最短–最长 {min(hours):.1f}–{max(hours):.1f} 小时"
        )
    zero, one = hours_by_bucket[0], hours_by_bucket[1]
    if zero and one:
        extra = statistics.median(one) - statistics.median(zero)
        lines.append(f"每多一次退回约多 {extra:.1f} 小时")
    else:
        lines.append("数据不足")
    print("\n".join(lines))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="stats.py",
        description="Review stats coordinator and reporter",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # record
    p_record = subparsers.add_parser("record", help="Record a review verdict")
    p_record.add_argument("--project", required=True, help="Project name")
    p_record.add_argument("--issue", required=True, help="Issue number")
    p_record.add_argument("--round", type=int, required=True, help="Round number")
    p_record.add_argument(
        "--verdict",
        choices=["PASS", "FAIL"],
        required=True,
        help="Review verdict (PASS/FAIL)",
    )
    p_record.add_argument("--impl-agent", required=True, help="Implementer agent")
    p_record.add_argument("--impl-account", required=True, help="Implementer account")
    p_record.add_argument("--impl-model", required=True, help="Implementer model")
    p_record.add_argument("--review-model", required=True, help="Reviewer model")
    p_record.add_argument("--impl-effort", default=None, help="Implementer thinking effort, if set")
    p_record.add_argument("--review-effort", default=None, help="Reviewer thinking effort, if set")
    p_record.add_argument(
        "--risk",
        choices=["low", "normal", "high"],
        required=True,
        help="Risk tier",
    )
    p_record.add_argument(
        "--cause",
        choices=["impl", "ticket", "preexisting", "reviewer"],
        default=None,
        help="Failure cause",
    )
    p_record.add_argument(
        "--fail-categories",
        default=None,
        help="Comma-separated FAIL categories (e.g. 1,4)",
    )
    p_record.add_argument(
        "--same-model",
        action="store_true",
        help="review shared the implementer's model because no other model was available",
    )
    p_record.add_argument("--timestamp", "--time", dest="timestamp", default=None, help=argparse.SUPPRESS)

    # delivery event
    p_delivery = subparsers.add_parser(
        "record-delivery",
        help="Record a successful delivery",
    )
    p_delivery.add_argument("--project", required=True, help="Project name")
    p_delivery.add_argument("--issue", required=True, help="Issue number")
    p_delivery.add_argument(
        "--dispatched-at",
        default=None,
        help="First implement dispatch timestamp",
    )
    p_delivery.add_argument("--merged-at", required=True, help="Merge timestamp")
    p_delivery.add_argument(
        "--risk",
        choices=["low", "normal", "high"],
        required=True,
        help="Risk tier",
    )
    p_delivery.add_argument(
        "--stage-times",
        default=None,
        help="Stage timestamps JSON string or file path",
    )
    p_delivery.add_argument(
        "--timestamp",
        default=None,
        help=argparse.SUPPRESS,
    )

    # main-red event
    p_main_red = subparsers.add_parser(
        "record-main-red",
        help="Record a post-merge main failure",
    )
    p_main_red.add_argument("--project", required=True, help="Project name")
    p_main_red.add_argument("--issue", required=True, help="Issue number")
    p_main_red.add_argument("--sha", required=True, help="Failing target commit")
    p_main_red.add_argument("--failure", default=None, help="Failure line from the code check")
    p_main_red.add_argument(
        "--timestamp",
        default=None,
        help=argparse.SUPPRESS,
    )

    # main-red incidents of one project
    p_incidents = subparsers.add_parser(
        "main-red",
        help="List main-red incidents of one project, one (project, sha) per line",
    )
    p_incidents.add_argument("--project", required=True, help="Project name, exactly as recorded")
    p_incidents.add_argument(
        "--since",
        default="all",
        help="Window (default: all), e.g. 7d or all",
    )

    # deploy confirmation failed (the deploy, not the code)
    p_deploy_failed = subparsers.add_parser(
        "record-deploy-failed",
        help="Record a failed deploy confirmation after a green post-merge check",
    )
    p_deploy_failed.add_argument("--project", required=True, help="Project name")
    p_deploy_failed.add_argument("--issue", required=True, help="Issue number")
    p_deploy_failed.add_argument("--sha", required=True, help="Target commit that was deployed")
    p_deploy_failed.add_argument("--failure", required=True, help="Failure line from the deploy check")
    p_deploy_failed.add_argument(
        "--timestamp",
        default=None,
        help=argparse.SUPPRESS,
    )

    # set-cause
    p_cause = subparsers.add_parser("set-cause", help="Set cause for a failed review round")
    p_cause.add_argument("--issue", required=True, help="Issue number")
    p_cause.add_argument("--round", type=int, required=True, help="Round number")
    p_cause.add_argument(
        "--cause",
        choices=["impl", "ticket", "preexisting", "reviewer"],
        required=True,
        help="Failure cause",
    )
    p_cause.add_argument("--project", default=None, help="Project name filter")

    # record-test-defect
    p_defect = subparsers.add_parser(
        "record-test-defect",
        help="Record a test defect fixed on an issue",
    )
    p_defect.add_argument("--project", required=True, help="Project name")
    p_defect.add_argument("--issue", required=True, help="Issue number")
    p_defect.add_argument("--test-file", required=True, help="Test file path")
    p_defect.add_argument(
        "--type",
        choices=list(TEST_DEFECT_TYPES),
        required=True,
        help="Test defect type (漏报/误报/不稳)",
    )
    p_defect.add_argument(
        "--cause",
        type=parse_test_cause,
        required=True,
        help="Rule cause (第N条 or 没管到)",
    )
    p_defect.add_argument(
        "--timestamp",
        default=None,
        help=argparse.SUPPRESS,
    )

    # close-test-cause
    p_close_cause = subparsers.add_parser(
        "close-test-cause",
        help="Close a recurring test-defect cause after handling it",
    )
    p_close_cause.add_argument(
        "--cause",
        type=lambda val: parse_test_cause(val, allow_max_range=True),
        required=True,
        help="Rule cause (第N条 or 没管到)",
    )
    p_close_cause.add_argument(
        "--how",
        choices=["自动检查", "改规矩"],
        required=True,
        help="How the cause was resolved",
    )
    p_close_cause.add_argument("--what", required=True, help="What automated check or rule change was made")
    p_close_cause.add_argument(
        "--why-not-check",
        default=None,
        help="Required when --how 改规矩: why it cannot be an automated check",
    )
    p_close_cause.add_argument(
        "--timestamp",
        default=None,
        help=argparse.SUPPRESS,
    )

    # report
    p_report = subparsers.add_parser("report", help="Generate weekly review report")
    p_report.add_argument(
        "--since",
        nargs="?",
        const="7d",
        default="7d",
        help="Report period window (default: 7d)",
    )
    p_report.add_argument(
        "--compare",
        action="store_true",
        help="Compare the current window with the adjacent previous window",
    )
    p_report.add_argument(
        "--by-effort",
        action="store_true",
        help="Group model rows as <model>@<effort>; records without effort count as <model>@default",
    )

    # rounds (read-only, via gh)
    p_rounds = subparsers.add_parser(
        "rounds",
        help="Print merge time of recent merged PRs grouped by REVIEW FAIL rounds (reads gh, writes nothing)",
    )
    p_rounds.add_argument("--days", type=int, default=14, help="Merged within the last N days (default: 14)")
    p_rounds.add_argument("--base", default=None, help="Only PRs whose base branch is this")
    p_rounds.add_argument("--repo", default=None, help="owner/name; default is the current checkout")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "record":
        return cmd_record(args)
    elif args.command == "record-delivery":
        return cmd_record_delivery(args)
    elif args.command == "record-main-red":
        return cmd_record_main_red(args)
    elif args.command == "main-red":
        return cmd_main_red(args)
    elif args.command == "record-deploy-failed":
        return cmd_record_deploy_failed(args)
    elif args.command == "set-cause":
        return cmd_set_cause(args)
    elif args.command == "record-test-defect":
        return cmd_record_test_defect(args)
    elif args.command == "close-test-cause":
        return cmd_close_test_cause(args)
    elif args.command == "report":
        return cmd_report(args)
    elif args.command == "rounds":
        return cmd_rounds(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
