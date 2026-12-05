#!/usr/bin/env python3
"""闲置上限检查：真起一份看板空转，超过 tools/idle_budget.json 的上限退出码 1。

- backend（#2702）：空转 180 秒，量写盘、数据库提交与子进程。
- page（#2703）：另起一份服务，真页面停在首页，量可见 180 秒和切到后台 120 秒里的请求数。
- all：依次跑 backend 和 page。
"""

from __future__ import annotations

import argparse
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import random
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parent.parent
BUDGET_PATH = ROOT / "tools" / "idle_budget.json"
FIXTURE_SRC = ROOT / "tests" / "fixtures" / "e2e"
OVERLAY_PATH = ROOT / "tests" / "fixtures" / "idle" / "overlay.json"
REC_BIN = ROOT / "tools" / "rec-bin"
IDLE_PAGE = ROOT / "ui" / "scripts" / "idle-page.mjs"

REQUIRED_FIELDS = ("id", "description", "unit", "baseline", "limit", "set_by", "note")
MEASURE_SECONDS = 180.0
SAMPLE_INTERVAL_SECONDS = 0.2
WARMUP_TIMEOUT_SECONDS = 180.0
STARTUP_TIMEOUT_SECONDS = 60.0
UI_BUILD_TIMEOUT_SECONDS = 240.0
CI_QUIET_SECONDS = 10.0
BOARD_MIN_BYTES = 10 * 1024
PAGE_PREFIX = "page_"
PAGE_VISIBLE_SECONDS = 180
PAGE_HIDDEN_SECONDS = 120
# 首屏各步的等待上限加起来约 5 分钟，另留起停浏览器的时间
PAGE_TIMEOUT_SECONDS = PAGE_VISIBLE_SECONDS + PAGE_HIDDEN_SECONDS + 360
PAGE_REQUEST_KINDS = ("board", "board_since", "catchup", "other")

_DROP_ENV = (
    "ORCBOARD_READONLY",
    "ORCBOARD_REC_REAL_PATH",
    "ORCBOARD_ALLOWED_HOSTS",
    "ORCBOARD_PROFILE_SECONDS",
)


def _is_separate(rel: str) -> bool:
    return rel == "server.log" or rel.startswith("board.db")


def snapshot(state_dir: str | Path) -> dict[str, tuple[int, int, int]]:
    """列出状态目录下所有文件（含子目录）的 (st_ino, st_size, st_mtime_ns)。"""
    root = Path(state_dir)
    out: dict[str, tuple[int, int, int]] = {}
    if not root.exists():
        return out
    for path in sorted(root.rglob("*")):
        try:
            if path.is_symlink() or not path.is_file():
                continue
            st = os.stat(path)
        except OSError:
            continue
        rel = path.relative_to(root).as_posix()
        out[rel] = (st.st_ino, st.st_size, st.st_mtime_ns)
    return out


def account(snapshots: list[dict[str, tuple[int, int, int]]]) -> dict:
    """按相邻快照对比规则累计写盘次数、字节数、wal 提交次数与单列文件。"""
    state_writes = 0
    state_write_bytes = 0
    db_commits = 0
    separate: dict[str, dict[str, int]] = {}

    for prev, curr in zip(snapshots, snapshots[1:]):
        # 整份替换是「写 .tmp 再改名」。取样碰上写到一半的 .tmp 时，它出现那一刻已记过一次；
        # 之后它变大、改名成正式文件都还是同一次写，只补上增量，不再记次数。
        renamed = {
            info[0]: info[1] for rel, info in prev.items()
            if rel.endswith(".tmp") and (rel not in curr or curr[rel][0] != info[0])
        }
        for rel, info in curr.items():
            ino, size, mtime_ns = info[0], info[1], info[2]
            prev_info = prev.get(rel)
            if ino in renamed and (prev_info is None or prev_info[0] != ino):
                writes, nbytes = 0, max(0, size - renamed[ino])
            elif rel.endswith(".tmp") and prev_info is not None and prev_info[0] == ino:
                writes, nbytes = 0, max(0, size - prev_info[1])
            elif prev_info is None:
                writes, nbytes = 1, size
            else:
                p_ino, p_size, p_mtime = prev_info[0], prev_info[1], prev_info[2]
                if ino != p_ino:
                    writes, nbytes = 1, size
                elif size != p_size:
                    writes, nbytes = 1, max(0, size - p_size)
                elif mtime_ns != p_mtime:
                    writes, nbytes = 1, 0
                else:
                    writes, nbytes = 0, 0
            if writes or nbytes:
                if _is_separate(rel):
                    entry = separate.setdefault(rel, {"writes": 0, "bytes": 0})
                    entry["writes"] += writes
                    entry["bytes"] += nbytes
                else:
                    state_writes += writes
                    state_write_bytes += nbytes

        prev_wal = prev.get("board.db-wal")
        curr_wal = curr.get("board.db-wal")
        if curr_wal is not None:
            if prev_wal is None or curr_wal[1] != prev_wal[1] or curr_wal[2] != prev_wal[2]:
                db_commits += 1

    return {
        "state_writes": state_writes,
        "state_write_bytes": state_write_bytes,
        "db_commits": db_commits,
        "separate": separate,
    }


def service_env(work: str | Path, port: int) -> dict[str, str]:
    """构造隔离启动 server.py 的环境变量，拒绝线上端口 7788。"""
    port_int = int(port)
    if port_int == 7788:
        raise ValueError("拒绝：7788 是线上看板端口，不能用于闲置检查")
    if not (1024 <= port_int <= 65535):
        raise ValueError(f"端口超出范围（1024–65535）：{port_int}")

    work_dir = Path(work).resolve()
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in _DROP_ENV and not k.startswith(("HERDR_", "HC_"))
    }
    caller_path = env.get("PATH", "")
    rec_bin = str(REC_BIN.resolve())
    env["PATH"] = f"{rec_bin}{os.pathsep}{caller_path}" if caller_path else rec_bin
    env["HOME"] = str(work_dir / "home")
    env["ORCBOARD_PORT"] = str(port_int)
    env["ORCBOARD_STATE"] = str(work_dir / "state" / "state.json")
    env["ORCBOARD_REMOTE_CONFIG"] = str(work_dir / "remote.json")
    env["ORCBOARD_UI_DIR"] = str(work_dir / "ui")
    env["ORCBOARD_REC_LOG"] = str(work_dir / "rec.log")
    env["ORCBOARD_REC_FIXTURES"] = str(work_dir / "fixtures")
    # tools/rec-bin 没有 cswap、agy-swap 的假命令：空串让看板当作没装（和 CI 机器一样），不在本机起真的账号工具。
    env["ORCBOARD_CSWAP"] = ""
    env["ORCBOARD_AGY_SWAP"] = ""
    return env


def _pick_free_port() -> int:
    for _ in range(30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if port != 7788:
            return port
    raise RuntimeError("无法分配可用的本地端口")


def _pad_state(state: dict, seed_cfg: dict, now: float) -> dict:
    rng = random.Random(int(seed_cfg.get("seed", 2702)))
    target_bytes = int(seed_cfg.get("target_bytes", 1048576))
    words = [
        "status", "board", "worker", "queue", "snapshot", "tracker",
        "digest", "archive", "record", "session", "latency", "window",
    ]

    def sentence(length: int) -> str:
        return " ".join(rng.choice(words) for _ in range(length))

    titles = state.setdefault("issue_titles", {})
    summaries = state.setdefault("issue_summaries", {})
    projects = state.setdefault("projects", {})
    answered = state.setdefault("lead_answered", {})

    base_dt = datetime.fromtimestamp(now, tz=timezone.utc)
    n_titles = int(seed_cfg.get("issue_titles_count", 1200))
    for idx in range(1000, 1000 + n_titles):
        key = f"demo-org/demo-repo#{idx}"
        titles.setdefault(
            key,
            {
                "src": f"Issue {idx} {sentence(8)}",
                "zh": f"工单 {idx} {sentence(4)}",
                "plain": f"工单 {idx} {sentence(4)}",
            },
        )

    n_summaries = min(300, int(seed_cfg.get("issue_summaries_count", 280)))
    for idx in range(1000, 1000 + n_summaries):
        key = f"demo-org/demo-repo#{idx}"
        ts = (base_dt - timedelta(minutes=(idx % 600) + 10)).strftime("%Y-%m-%dT%H:%M:%SZ")
        summaries.setdefault(
            key,
            {
                "updated_at": ts,
                "summary": f"概要 {idx}：{sentence(24)}。",
                "checks": [
                    {"text": f"验收检查 {k}：{sentence(8)}", "done": (k % 2 == 0)}
                    for k in range(1, 5)
                ],
            },
        )

    n_projects = int(seed_cfg.get("projects_count", 12))
    items_per = int(seed_cfg.get("items_per_project", 25))
    for p_idx in range(1, n_projects + 1):
        wid = f"w-idle-{p_idx:02d}"
        proj = projects.setdefault(
            wid,
            {
                "items": [],
                "next_id": items_per + 1,
                "summary": f"历史工作区 {p_idx}：{sentence(10)}",
                "cursors": {f"/tmp/fake-transcript-{p_idx}.jsonl": 120 + p_idx},
                "inferred_at": now - 3600.0 - p_idx,
            },
        )
        items = proj.setdefault("items", [])
        for it_idx in range(1, items_per + 1):
            items.append(
                {
                    "id": f"it-{wid}-{it_idx}",
                    "issue": f"#{2000 + p_idx * 100 + it_idx}",
                    "title": f"历史事项 {p_idx}-{it_idx}：{sentence(8)}",
                    "state": "CLOSED" if it_idx % 3 else "OPEN",
                    "status": "done" if it_idx % 3 else "idle",
                    "agents": [f"worker-{it_idx % 4 + 1}"],
                    "changed_at": now - 7200.0 - it_idx * 10,
                }
            )

    n_answered = int(seed_cfg.get("lead_answered_count", 60))
    for a_idx in range(1, n_answered + 1):
        wid = f"w-idle-{(a_idx % max(1, n_projects)) + 1:02d}"
        at_str = (base_dt - timedelta(hours=(a_idx % 48) + 1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        answered.setdefault(wid, []).append(
            {
                "question": f"历史问题 {a_idx}：{sentence(10)}？",
                "answer": f"A（{sentence(4)}）",
                "at": at_str,
            }
        )

    extra_idx = 1000 + n_titles
    while len(json.dumps(state, ensure_ascii=False).encode("utf-8")) < target_bytes:
        key = f"demo-org/demo-repo#{extra_idx}"
        titles[key] = {
            "src": f"Issue {extra_idx} {sentence(16)}",
            "zh": f"工单 {extra_idx} {sentence(8)}",
            "plain": f"工单 {extra_idx} {sentence(8)}",
        }
        extra_idx += 1
    return state


def _shift_jsonl_timestamps(home_dir: Path, now: float) -> None:
    files = sorted(home_dir.rglob("*.jsonl"))
    rows: dict[Path, list] = {}
    latest = None
    for path in files:
        items = []
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            items.append(row)
            raw = row.get("timestamp") if isinstance(row, dict) else None
            if isinstance(raw, str):
                stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if latest is None or stamp > latest:
                    latest = stamp
        rows[path] = items

    if latest is None:
        return
    target = datetime.fromtimestamp(now, tz=timezone.utc) - timedelta(minutes=5)
    shift = target - latest
    for path, items in rows.items():
        for row in items:
            raw = row.get("timestamp") if isinstance(row, dict) else None
            if isinstance(raw, str):
                moved = datetime.fromisoformat(raw.replace("Z", "+00:00")) + shift
                row["timestamp"] = moved.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in items), encoding="utf-8")


def _prepare_world(work: Path) -> None:
    fixtures_dir = work / "fixtures"
    shutil.copytree(FIXTURE_SRC, fixtures_dir)
    overlay = json.loads(OVERLAY_PATH.read_text(encoding="utf-8"))

    snap_path = fixtures_dir / "herdr_api_snapshot.json"
    snap_doc = json.loads(snap_path.read_text(encoding="utf-8"))
    snap_body = snap_doc["result"]["snapshot"]
    snap_patch = overlay.get("snapshot") or {}
    if "focused_workspace_id" in snap_patch:
        snap_body["focused_workspace_id"] = snap_patch["focused_workspace_id"]
    snap_body.setdefault("panes", []).extend(snap_patch.get("panes") or [])
    snap_body.setdefault("agents", []).extend(snap_patch.get("agents") or [])
    snap_path.write_text(json.dumps(snap_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    for filename, content in (overlay.get("agent_read") or {}).items():
        (fixtures_dir / filename).write_text(content, encoding="utf-8")

    now = time.time()
    state_fixture_path = fixtures_dir / "state.json"
    state_doc = json.loads(state_fixture_path.read_text(encoding="utf-8"))
    state_doc = _pad_state(state_doc, overlay.get("state_seed") or {}, now)
    state_fixture_path.write_text(json.dumps(state_doc, ensure_ascii=False), encoding="utf-8")

    state_dir = work / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(state_fixture_path, state_dir / "state.json")

    home_dir = work / "home"
    if (fixtures_dir / "home").is_dir():
        shutil.copytree(fixtures_dir / "home", home_dir)
    else:
        home_dir.mkdir(parents=True, exist_ok=True)
    _shift_jsonl_timestamps(home_dir, now)
    (work / "remote.json").write_text('{"devices": [], "hosts": []}\n', encoding="utf-8")


def _build_ui(work: Path) -> None:
    env = {k: v for k, v in os.environ.items() if k not in _DROP_ENV}
    env["HOME"] = str(work / "home")
    deps_dir = env.get("ORCBOARD_FIXTURE_UI_DEPS_DIR") or str(work / "ui-deps")
    env["ORCBOARD_UI_DEPS_DIR"] = deps_dir
    ui_dir = work / "ui"
    res = subprocess.run(
        [sys.executable, str(ROOT / "orcboard"), "ui-build", "--dir", str(ui_dir)],
        cwd=str(ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=UI_BUILD_TIMEOUT_SECONDS,
        check=False,
    )
    if res.returncode != 0 or not (ui_dir / "current" / "index.html").is_file():
        raise RuntimeError(f"ui-build 失败（退出码 {res.returncode}）：\n{res.stdout}\n{res.stderr}")


def _http_get(url: str, timeout: float = 5.0) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "idle_budget"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _http_json(url: str, timeout: float = 5.0) -> dict:
    return json.loads(_http_get(url, timeout=timeout).decode("utf-8"))


def _ci_queue_gh_calls(perf_snap: dict) -> int:
    by_tc = (perf_snap.get("spawns") or {}).get("by_thread_command") or {}
    total = 0
    for key, count in by_tc.items():
        if " " not in key:
            continue
        thread, cmd = key.split(" ", 1)
        if (thread == "ci-queue" or thread.startswith("ci-read")) and (cmd == "gh" or cmd.startswith("gh ")):
            total += int(count)
    return total


def _spawns_by_thread_command(perf_snap: dict) -> dict[tuple[str, str], int]:
    by_minute = (perf_snap.get("spawns") or {}).get("by_minute") or {}
    counts: dict[tuple[str, str], int] = {}
    for entries in by_minute.values():
        for entry in entries:
            key = (str(entry.get("thread") or ""), str(entry.get("command") or ""))
            counts[key] = counts.get(key, 0) + int(entry.get("count") or 0)
    return counts


def _spawns_total(perf_snap: dict) -> int:
    return sum(_spawns_by_thread_command(perf_snap).values())


def _wait_ready(proc: subprocess.Popen, port: int) -> None:
    deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
    health_url = f"http://127.0.0.1:{port}/api/health"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server.py 提前退出（退出码 {proc.returncode}）")
        try:
            _http_get(health_url, timeout=2.0)
            return
        except (urllib.error.URLError, OSError):
            time.sleep(0.5)
    raise TimeoutError(f"{STARTUP_TIMEOUT_SECONDS:.0f} 秒内端口 {port} 的 /api/health 未就绪")


def _warmup(proc: subprocess.Popen, port: int) -> None:
    deadline = time.monotonic() + WARMUP_TIMEOUT_SECONDS
    board_url = f"http://127.0.0.1:{port}/api/board"
    perf_url = f"http://127.0.0.1:{port}/api/perf"

    board_bytes = 0
    board_ok = False
    poll_rounds = 0
    watch_rounds = 0
    infer_rounds = 0
    ci_gh = 0
    ci_quiet = 0.0
    last_ci_gh = 0
    ci_last_changed_at: float | None = None

    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"热身期间 server.py 提前退出（退出码 {proc.returncode}）")
        now_mono = time.monotonic()

        if not board_ok:
            try:
                raw_board = _http_get(board_url, timeout=5.0)
                board_bytes = len(raw_board)
                board_ok = board_bytes > BOARD_MIN_BYTES
            except (urllib.error.URLError, OSError):
                pass

        try:
            perf_snap = _http_json(perf_url, timeout=5.0)
        except (urllib.error.URLError, OSError, ValueError):
            time.sleep(0.5)
            continue

        threads = perf_snap.get("threads") or {}
        poll_rounds = int((threads.get("poll") or {}).get("rounds") or 0)
        watch_rounds = int((threads.get("watch") or {}).get("rounds") or 0)
        infer_rounds = int((threads.get("infer") or {}).get("rounds") or 0)

        ci_gh = _ci_queue_gh_calls(perf_snap)
        if ci_gh > 0:
            if ci_gh != last_ci_gh or ci_last_changed_at is None:
                last_ci_gh = ci_gh
                ci_last_changed_at = now_mono
            ci_quiet = now_mono - ci_last_changed_at
        else:
            ci_quiet = 0.0

        threads_ok = poll_rounds >= 5 and watch_rounds >= 1 and infer_rounds >= 1
        ci_ok = ci_gh > 0 and ci_quiet >= CI_QUIET_SECONDS
        if board_ok and threads_ok and ci_ok:
            return
        time.sleep(1.0)

    stuck = []
    if not board_ok:
        stuck.append(f"/api/board={board_bytes}B（需 >{BOARD_MIN_BYTES}B）")
    if poll_rounds < 5:
        stuck.append(f"poll={poll_rounds}/5")
    if watch_rounds < 1:
        stuck.append(f"watch={watch_rounds}/1")
    if infer_rounds < 1:
        stuck.append(f"infer={infer_rounds}/1")
    if ci_gh <= 0:
        stuck.append("CI 队列线程尚无 gh 调用")
    elif ci_quiet < CI_QUIET_SECONDS:
        stuck.append(f"CI 队列 gh={ci_gh} 静默仅 {ci_quiet:.1f}s/{CI_QUIET_SECONDS:.0f}s")
    raise TimeoutError(f"热身超过 {WARMUP_TIMEOUT_SECONDS:.0f} 秒，卡在：{', '.join(stuck)}")


def _stop_process(proc: subprocess.Popen | None) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5.0)


@contextmanager
def _running_board() -> Iterator[tuple[subprocess.Popen, int, dict[str, str]]]:
    """在隔离夹具世界起一份真实服务并热身，给出（进程、端口、环境变量）；退出时停服务、删临时目录。"""
    work = Path(tempfile.mkdtemp(prefix="idle-budget-work-"))
    proc: subprocess.Popen | None = None
    log_fh = None
    try:
        _prepare_world(work)
        _build_ui(work)
        port = _pick_free_port()
        env = service_env(work, port)
        log_fh = open(work / "server.log", "wb")
        proc = subprocess.Popen(
            [sys.executable, str(ROOT / "server.py")],
            cwd=str(ROOT),
            env=env,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
        )
        _wait_ready(proc, port)
        _warmup(proc, port)
        yield proc, port, env
    finally:
        _stop_process(proc)
        if log_fh is not None:
            try:
                log_fh.close()
            except OSError:
                pass
        shutil.rmtree(work, ignore_errors=True)


def measure_backend() -> dict:
    """热身后空转 180 秒并采集后台指标。"""
    with _running_board() as (proc, port, env):
        state_dir = Path(env["ORCBOARD_STATE"]).parent
        perf_url = f"http://127.0.0.1:{port}/api/perf"
        perf_start = _http_json(perf_url, timeout=5.0)
        snapshots = [snapshot(state_dir)]

        start_mono = time.monotonic()
        end_mono = start_mono + MEASURE_SECONDS
        next_tick = start_mono + SAMPLE_INTERVAL_SECONDS
        while True:
            now_mono = time.monotonic()
            if now_mono >= end_mono:
                break
            sleep_for = min(end_mono, next_tick) - now_mono
            if sleep_for > 0:
                time.sleep(sleep_for)
            if proc.poll() is not None:
                raise RuntimeError(f"测量期间 server.py 提前退出（退出码 {proc.returncode}）")
            snapshots.append(snapshot(state_dir))
            next_tick += SAMPLE_INTERVAL_SECONDS

        perf_end = _http_json(perf_url, timeout=5.0)
        acc = account(snapshots)

        start_tc = _spawns_by_thread_command(perf_start)
        end_tc = _spawns_by_thread_command(perf_end)
        delta_tc: dict[str, int] = {}
        for key in sorted(set(start_tc) | set(end_tc)):
            diff = end_tc.get(key, 0) - start_tc.get(key, 0)
            if diff > 0:
                delta_tc[f"{key[0]} {key[1]}"] = diff

        spawns = _spawns_total(perf_end) - _spawns_total(perf_start)
        poll_start = int(((perf_start.get("threads") or {}).get("poll") or {}).get("rounds") or 0)
        poll_end = int(((perf_end.get("threads") or {}).get("poll") or {}).get("rounds") or 0)

        return {
            "state_write_bytes": acc["state_write_bytes"],
            "state_writes": acc["state_writes"],
            "db_commits": acc["db_commits"],
            "spawns": spawns,
            "poll_rounds": poll_end - poll_start,
            "separate": acc["separate"],
            "spawns_by_thread_command": delta_tc,
        }


def measure_page() -> str:
    """另起一份服务，跑 ui/scripts/idle-page.mjs，返回它的标准输出（一行 JSON）。"""
    with _running_board() as (proc, port, _env):
        browser = subprocess.Popen(
            ["node", str(IDLE_PAGE), f"http://127.0.0.1:{port}/", str(PAGE_VISIBLE_SECONDS), str(PAGE_HIDDEN_SECONDS)],
            cwd=str(ROOT / "ui"),
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            out, _ = browser.communicate(timeout=PAGE_TIMEOUT_SECONDS)
        finally:
            _stop_process(browser)
        if browser.returncode != 0:
            raise RuntimeError(f"idle-page.mjs 失败（退出码 {browser.returncode}）")
        if proc.poll() is not None:
            raise RuntimeError(f"测量期间 server.py 提前退出（退出码 {proc.returncode}）")
        return out


def _page_counts(line: str) -> tuple[dict, dict[str, int]]:
    """解析 idle-page.mjs 的一行 JSON；缺段、缺键都抛异常，不当成 0 个请求。"""
    doc = json.loads(line)
    visible = {kind: int(doc["visible"][kind]) for kind in PAGE_REQUEST_KINDS}
    hidden = {kind: int(doc["hidden"][kind]) for kind in PAGE_REQUEST_KINDS}
    return doc, {
        "page_board_gets": visible["board"] + visible["board_since"],
        "page_catchup_gets": visible["catchup"],
        "page_other_gets": visible["other"],
        "page_hidden_gets": sum(hidden.values()),
    }


def _validate_budget(budget_data: object) -> list[str]:
    if not isinstance(budget_data, dict):
        return ["配置错：idle_budget.json 顶层必须是 JSON 对象"]
    items = budget_data.get("items")
    if not isinstance(items, list) or not items:
        return ["配置错：idle_budget.json 缺少非空 'items' 列表"]
    errors: list[str] = []
    for idx, item in enumerate(items, 1):
        if not isinstance(item, dict):
            errors.append(f"配置错：items[{idx}] 不是对象")
            continue
        label = item.get("id") or f"items[{idx}]"
        for field in REQUIRED_FIELDS:
            if field not in item:
                errors.append(f"配置错：{label} 缺少字段 '{field}'")
    return errors


def _report_path(name: str) -> Path:
    runner_temp = os.environ.get("RUNNER_TEMP")
    if runner_temp:
        base = Path(runner_temp)
    else:
        base = Path(tempfile.gettempdir())
    base.mkdir(parents=True, exist_ok=True)
    return base / name


def _judge_and_report(items: list[dict], measured: dict, report_name: str) -> bool:
    has_failure = False
    rows: list[dict] = []

    print(f"{'指标':<22} {'量到':>12} {'上限':>12} {'单位':<10} {'状态'}")
    print("-" * 72)

    for item in items:
        item_id = item["id"]
        limit = item["limit"]
        unit = item["unit"]
        val = measured.get(item_id)

        suggestion = None
        if limit is None:
            status = "待定"
            limit_text = "待定"
            extra = ""
        elif val is None:
            has_failure = True
            status = "FAIL"
            limit_text = str(limit)
            extra = " -- 未量到该项"
        elif val > limit:
            has_failure = True
            status = "FAIL"
            limit_text = str(limit)
            extra = f" -- 超出上限（{val} > {limit}）"
        else:
            status = "OK"
            limit_text = str(limit)
            extra = ""
            if limit > 0 and val <= limit * 0.70:
                suggestion = min(limit - 1, max(val, math.ceil(val * 1.2)))
                if suggestion < limit:
                    extra = f" -- 可以下调到 {suggestion}"

        val_text = "-" if val is None else str(val)
        print(f"{item_id:<22} {val_text:>12} {limit_text:>12} {unit:<10} [{status}]{extra}")
        rows.append(
            {
                "id": item_id,
                "description": item["description"],
                "unit": unit,
                "baseline": item["baseline"],
                "limit": limit,
                "set_by": item["set_by"],
                "note": item["note"],
                "measured": val,
                "status": status,
                "suggestion": suggestion,
            }
        )

    poll_rounds = measured.get("poll_rounds")
    if poll_rounds is not None:
        print(f"\npoll_rounds: {poll_rounds}")

    separate = measured.get("separate")
    if isinstance(separate, dict) and separate:
        print("\n单独列出的文件（不计入 state_writes）：")
        for rel in sorted(separate):
            rec = separate[rel]
            print(f"  {rel:<24} writes={rec.get('writes', 0):>6}  bytes={rec.get('bytes', 0)}")

    spawns_detail = measured.get("spawns_by_thread_command")
    if isinstance(spawns_detail, dict) and spawns_detail:
        print("\n子进程明细（thread command）：")
        for key, cnt in sorted(spawns_detail.items(), key=lambda kv: (-kv[1], kv[0])):
            print(f"  {key:<36} {cnt}")

    page = measured.get("page")
    if isinstance(page, dict):
        print("\n页面各阶段（load 是首屏，不判定）：")
        for phase, rec in page.items():
            print(f"  {phase}: {json.dumps(rec, ensure_ascii=False)}")

    report = {
        "items": rows,
        "poll_rounds": poll_rounds,
        "separate": separate or {},
        "spawns_by_thread_command": spawns_detail or {},
        "page": page or {},
    }
    report_file = _report_path(report_name)
    report_file.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n报告已写入：{report_file}")
    return not has_failure


def _load_items() -> list[dict] | None:
    """读预算文件；有错就打印「配置错」并返回 None。"""
    path = Path(BUDGET_PATH)
    if not path.is_file():
        print(f"配置错：预算文件不存在 {path}")
        return None
    try:
        budget_data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"配置错：无法解析 {path}：{exc}")
        return None

    errors = _validate_budget(budget_data)
    if errors:
        for err in errors:
            print(err)
        return None
    return budget_data["items"]


def run_backend(items: list[dict]) -> bool:
    return _judge_and_report(items, measure_backend(), "idle-budget.json")


def run_page(items: list[dict]) -> bool:
    doc, counts = _page_counts(measure_page())
    return _judge_and_report(items, {**counts, "page": doc}, "idle-budget-page.json")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="闲置上限检查（#2702、#2703）")
    subparsers = parser.add_subparsers(dest="subcommand", required=True)
    subparsers.add_parser("backend", help="起隔离夹具实例空转 180 秒并核对后台上限")
    subparsers.add_parser("page", help="起隔离夹具实例，真页面停在首页，核对请求数上限")
    subparsers.add_parser("all", help="依次跑 backend 和 page")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    items = _load_items()
    if items is None:
        return 1
    groups = {
        "backend": [item for item in items if not str(item["id"]).startswith(PAGE_PREFIX)],
        "page": [item for item in items if str(item["id"]).startswith(PAGE_PREFIX)],
    }
    runners = {"backend": run_backend, "page": run_page}
    wanted = list(groups) if args.subcommand == "all" else [args.subcommand]
    for name in wanted:
        if not groups[name]:
            print(f"配置错：idle_budget.json 没有 {name} 的项目")
            return 1

    ok = True
    for name in wanted:
        print(f"== {name} ==", flush=True)
        ok = runners[name](groups[name]) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
