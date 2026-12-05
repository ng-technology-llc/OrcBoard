#!/usr/bin/env python3
"""Performance budget enforcement in CI (#753, Refactor Plan Appendix G).

Measures deterministic performance metrics under fixed fixtures:
- Response bytes (raw & gzip -6) for /api/board
- External process execution calls per Poller & Watch round
- Lock acquisitions per Poller round

Budget rules:
- Measured value exceeding limit fails the check (exit 1).
- Measured value >10% below limit prints a suggestion to lower limit, without failing.
- Raising limit above baseline (or baseline*1.10 for bytes) requires 'raised_because'
  describing the reason and PR number.
- Each item is measured twice; non-deterministic variance fails the check.
- An item with limit: null is printed as "待定" and does not fail.
"""

import gzip
import json
import math
import os
import re
import shutil
import sys
import threading
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "tools") not in sys.path:
    sys.path.insert(0, str(ROOT / "tools"))

BUDGET_JSON_PATH = ROOT / "tools" / "perf_budget.json"


class CountingLock:
    """A lock wrapper that counts acquire / context-entry invocations."""

    def __init__(self, raw_lock=None):
        self._raw = raw_lock or threading.Lock()
        self.count = 0

    def acquire(self, *args, **kwargs):
        self.count += 1
        return self._raw.acquire(*args, **kwargs)

    def release(self, *args, **kwargs):
        return self._raw.release(*args, **kwargs)

    def __enter__(self):
        self.count += 1
        return self._raw.__enter__()

    def __exit__(self, *args, **kwargs):
        return self._raw.__exit__(*args, **kwargs)


def measure_board_bytes(now=1731571200.0):
    """Measures raw and gzip -6 payload bytes using composite benchmark world."""
    from tests.fixtures.board_world import build_benchmark_payload

    payload = build_benchmark_payload(now=now)
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    gz = gzip.compress(raw, compresslevel=6)
    return len(raw), len(gz)


def measure_poller_round():
    """Measures external exec calls and lock acquires in one Poller.tick round."""
    from tests.fixtures.board_world import create_benchmark_world
    import jobs.inferrer
    import web.app

    snap_data, tracker, facts = create_benchmark_world()
    exec_counts = {"herdr": 0, "watcher": 0, "ci_queue": 0, "infer": 0}

    def fake_herdr_run(*args, **kwargs):
        exec_counts["herdr"] += 1
        if args and args[0] == "api" and len(args) > 1 and args[1] == "snapshot":
            return json.dumps({"result": {"snapshot": snap_data}})
        return ""

    def fake_watcher_run(*args, **kwargs):
        exec_counts["watcher"] += 1
        return ""

    def fake_ci_run_gh(*args, **kwargs):
        exec_counts["ci_queue"] += 1
        return 0, "[]", ""

    def fake_infer_call_model(*args, **kwargs):
        exec_counts["infer"] += 1
        return {}, {}

    poller = web.app.Poller()
    poller.inferrer = jobs.inferrer.Inferrer(poller)
    poller.tracker = tracker
    poller.facts = facts
    lock = CountingLock()
    poller.lock = lock

    real_which = shutil.which

    def fake_which(cmd, *args, **kwargs):
        if cmd == "hc":
            return None
        return real_which(cmd, *args, **kwargs)

    with mock.patch("shutil.which", side_effect=fake_which), \
         mock.patch("orc.base._hc._run", side_effect=AssertionError("perf_budget must not call _hc._run")), \
         mock.patch("orc.base._herdr._run", side_effect=fake_herdr_run), \
         mock.patch("watcher._run", side_effect=fake_watcher_run), \
         mock.patch("ci_queue._run_gh", side_effect=fake_ci_run_gh), \
         mock.patch("infer.call_model", side_effect=fake_infer_call_model), \
         mock.patch("infer.available_models", return_value=[]), \
         mock.patch("store.state.save_tracker"):
        poller.tick()

    total_exec = sum(exec_counts.values())
    return total_exec, lock.count, exec_counts


def measure_watch_round():
    """Measures external exec calls in one Watch collection round."""
    from tests.fixtures.board_world import create_benchmark_world
    import jobs.inferrer
    import web.app

    snap_data, tracker, facts = create_benchmark_world()
    exec_counts = {"herdr": 0, "watcher": 0, "ci_queue": 0, "infer": 0}

    def fake_herdr_run(*args, **kwargs):
        exec_counts["herdr"] += 1
        return ""

    def fake_watcher_run(*args, **kwargs):
        exec_counts["watcher"] += 1
        return ""

    def fake_ci_run_gh(*args, **kwargs):
        exec_counts["ci_queue"] += 1
        return 0, "[]", ""

    def fake_infer_call_model(*args, **kwargs):
        exec_counts["infer"] += 1
        return {}, {}

    poller = web.app.Poller()
    poller.tracker = tracker
    poller.facts = facts

    real_which = shutil.which

    def fake_which(cmd, *args, **kwargs):
        if cmd == "hc":
            return None
        return real_which(cmd, *args, **kwargs)

    with mock.patch("shutil.which", side_effect=fake_which), \
         mock.patch("orc.base._hc._run", side_effect=AssertionError("perf_budget must not call _hc._run")), \
         mock.patch("orc.base._herdr._run", side_effect=fake_herdr_run), \
         mock.patch("watcher._run", side_effect=fake_watcher_run), \
         mock.patch("ci_queue._run_gh", side_effect=fake_ci_run_gh), \
         mock.patch("infer.call_model", side_effect=fake_infer_call_model), \
         mock.patch("infer.available_models", return_value=[]), \
         mock.patch("store.state.save_tracker"):
        projects = tracker.projects
        now = 1731571200.0
        poller.watcher.reader = mock.MagicMock()
        poller.watcher.reader.known.return_value = True
        poller.watcher.reader.read.return_value = ([], 0)
        poller.watcher.reader.last_reply.return_value = ""
        poller.watcher.reader.commands.return_value = []
        poller.watcher.reader.background.return_value = []
        poller.watcher.collect(snap_data, projects, now)

    total_exec = sum(exec_counts.values())
    return total_exec, exec_counts


def compute_backend_metrics():
    """Collects all backend metrics once."""
    board_raw, board_gz = measure_board_bytes()
    poll_execs, poll_locks, _ = measure_poller_round()
    watch_execs, _ = measure_watch_round()

    return {
        "board_bytes": board_raw,
        "board_gzip_bytes": board_gz,
        "poll_round_exec_calls": poll_execs,
        "poll_round_lock_acquires": poll_locks,
        "watch_round_exec_calls": watch_execs,
    }


def max_initial_limit(item):
    """Calculates the allowed initial limit before requiring raised_because."""
    baseline = item.get("baseline")
    if baseline is None:
        return None
    unit = item.get("unit")
    if unit == "bytes":
        return math.ceil(baseline * 1.10)
    return baseline


def check_budget_file_rules(budget_data):
    """Verifies that items in perf_budget.json comply with budget rules."""
    errors = []
    items = budget_data.get("items", [])
    if not items:
        errors.append("perf_budget.json: 'items' list is empty or missing")

    for item in items:
        item_id = item.get("id", "<missing id>")
        limit = item.get("limit")
        baseline = item.get("baseline")

        for req in ("id", "description", "unit", "set_by", "note"):
            if req not in item:
                errors.append(f"{item_id}: missing required field '{req}'")

        if limit is None:
            continue

        allowed_init = max_initial_limit(item)
        if allowed_init is not None and limit > allowed_init:
            raised_because = item.get("raised_because")
            if not raised_because or not re.search(r"#\d+", str(raised_because)):
                errors.append(
                    f"{item_id}: limit ({limit}) 超过初值上限 ({allowed_init})，必须填写 'raised_because' 说明原因及 PR 号（如 #123）"
                )
    return errors


def run_checks(budget_path=None, print_fn=print):
    """Runs all backend budget checks and validates budget configuration.

    Returns (is_ok, summary_lines).
    """
    path = Path(budget_path or BUDGET_JSON_PATH)
    if not path.is_file():
        print_fn(f"错误: 预算文件不存在: {path}")
        return False, [f"文件不存在: {path}"]

    try:
        budget_data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        print_fn(f"错误: 无法解析 {path}: {exc}")
        return False, [f"解析失败: {exc}"]

    # 1. 静态规则校验
    file_errors = check_budget_file_rules(budget_data)
    if file_errors:
        for err in file_errors:
            print_fn(f"配置错误: {err}")
        return False, file_errors

    # 2. 动态测量（连量两次）
    run1 = compute_backend_metrics()
    run2 = compute_backend_metrics()

    diffs = []
    for k, v1 in run1.items():
        v2 = run2.get(k)
        if v1 != v2:
            diffs.append(f"{k}: 两次测量结果不同 (第一次={v1}, 第二次={v2})")

    if diffs:
        for d in diffs:
            print_fn(f"不确定性失败: {d}")
        return False, diffs

    measured_map = run1
    items_by_id = {item["id"]: item for item in budget_data.get("items", [])}

    has_failure = False
    output_lines = []

    for item in budget_data.get("items", []):
        item_id = item["id"]
        limit = item.get("limit")
        baseline = item.get("baseline")
        unit = item.get("unit", "")
        desc = item.get("description", item_id)

        if limit is None:
            line = f"{item_id:<32} [待定] {desc} (set_by: {item.get('set_by')})"
            print_fn(line)
            output_lines.append(line)
            continue

        if item_id not in measured_map:
            # 外部指标由前端页面检查校验，perf_budget.py 仅打印其配置上限
            line = f"{item_id:<32} 上限: {limit} {unit} (页面检查由端到端检查核对)"
            print_fn(line)
            output_lines.append(line)
            continue

        measured = measured_map[item_id]
        status = "OK"
        extra = ""

        if measured > limit:
            has_failure = True
            status = "FAILED"
            extra = f" -- 超过预算上限 ({measured} > {limit} {unit})"
        elif limit > 0 and measured < limit * 0.9:
            suggested = math.ceil(measured * 1.10) if unit == "bytes" else measured
            extra = f" -- 当前值较低，可以下调到 {suggested} {unit}"

        line = f"{item_id:<32} 量到: {measured} / 上限: {limit} {unit} [{status}]{extra}"
        print_fn(line)
        output_lines.append(line)

    return not has_failure, output_lines


def main():
    ok, _ = run_checks()
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
