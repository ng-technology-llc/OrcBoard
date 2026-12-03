#!/usr/bin/env python3
"""Performance measurement tool for orcboard.

Provides subcommands to inspect thread CPU, subprocess spawn rates, memory usage,
board endpoint metrics, log statistics, and read-only instance profiling.
Only uses the standard library. Only issues GET requests to orcboard.
"""

import argparse
from datetime import datetime, timezone
import gzip
import json
import os
from pathlib import Path
import pstats
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request


def _get_json(url: str, timeout: float = 10.0) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "perf_probe"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _cmd_threads(args):
    url = f"http://127.0.0.1:{args.port}/api/perf"
    try:
        data = _get_json(url)
    except Exception as e:
        sys.stderr.write(f"perf_probe: failed to fetch {url}: {e}\n")
        return 1

    threads = data.get("threads", {})
    sorted_threads = sorted(
        threads.items(),
        key=lambda item: (item[1].get("cpu_per_minute", 0.0), item[1].get("median_cpu_seconds", 0.0)),
        reverse=True,
    )

    if args.json:
        print(json.dumps([{"name": k, **v} for k, v in sorted_threads], ensure_ascii=False, indent=2))
        return 0

    header = f"{'Thread':<18} {'Rounds':>8} {'Total CPU(s)':>14} {'Median(s)':>12} {'p90(s)':>10} {'Max(s)':>10} {'CPU/min(s)':>12}"
    print(header)
    print("-" * len(header))
    for name, info in sorted_threads:
        print(
            f"{name:<18} "
            f"{info.get('rounds', 0):>8} "
            f"{info.get('cpu_seconds_total', 0.0):>14.4f} "
            f"{info.get('median_cpu_seconds', 0.0):>12.4f} "
            f"{info.get('p90_cpu_seconds', 0.0):>10.4f} "
            f"{info.get('max_cpu_seconds', 0.0):>10.4f} "
            f"{info.get('cpu_per_minute', 0.0):>12.4f}"
        )
    return 0


def _cmd_spawns(args):
    url = f"http://127.0.0.1:{args.port}/api/perf"
    try:
        data = _get_json(url)
    except Exception as e:
        sys.stderr.write(f"perf_probe: failed to fetch {url}: {e}\n")
        return 1

    spawns = data.get("spawns", {})
    by_minute = spawns.get("by_minute", {})
    commands = spawns.get("commands", {})
    by_thread_command = spawns.get("by_thread_command", {})

    total_minutes = len(by_minute) or 1
    total_hours = total_minutes / 60.0

    # Count gh total and ci-queue gh
    gh_total = sum(v for k, v in commands.items() if k == "gh" or k.startswith("gh "))
    ci_queue_gh = sum(v for k, v in by_thread_command.items() if k.startswith("ci-queue gh"))

    gh_per_hour = gh_total / total_hours
    ci_gh_per_hour = ci_queue_gh / total_hours

    if args.json:
        result = {
            "by_minute": by_minute,
            "commands": commands,
            "by_thread_command": by_thread_command,
            "gh": {
                "total_count": gh_total,
                "ci_queue_count": ci_queue_gh,
                "per_hour": round(gh_per_hour, 2),
                "ci_queue_per_hour": round(ci_gh_per_hour, 2),
            },
        }
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    print("=== 子进程按命令统计（最近 3 小时） ===")
    print(f"{'Command':<24} {'Count':>8} {'Per Minute':>12}")
    print("-" * 46)
    for cmd, cnt in sorted(commands.items(), key=lambda x: x[1], reverse=True):
        rate = cnt / total_minutes
        print(f"{cmd:<24} {cnt:>8} {rate:>12.2f}")

    print("\n=== N9 关键指标单列 ===")
    print(f"gh 总调用: {gh_total} 次（约 {gh_per_hour:.1f} 次/小时）")
    print(f"其中 ci-queue 线程: {ci_queue_gh} 次（约 {ci_gh_per_hour:.1f} 次/小时）")
    return 0


def _cmd_memory(args):
    pid = args.pid
    if not pid:
        port = args.port
        try:
            out = subprocess.check_output(
                ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
                text=True,
            ).strip()
            pids = out.split()
            if not pids:
                sys.stderr.write(f"perf_probe: 未在端口 {port} 上找到监听进程\n")
                return 1
            pid = int(pids[0])
        except Exception as e:
            sys.stderr.write(f"perf_probe: 查找端口 {port} 进程失败: {e}\n")
            return 1

    total_seconds = args.minutes * 60.0
    interval = args.every
    end_time = time.time() + total_seconds

    samples = []
    if not args.json:
        print(f"开始监控 PID {pid} 常驻内存，总时长 {args.minutes:.1f} 分钟，每 {interval:.0f} 秒一次...")

    while True:
        now = time.time()
        try:
            out = subprocess.check_output(["ps", "-o", "rss=", "-p", str(pid)], text=True).strip()
            rss_kb = float(out) if out else 0.0
            rss_mb = rss_kb / 1024.0
            dt_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            sample = {"time": dt_str, "timestamp": now, "rss_kb": rss_kb, "rss_mb": round(rss_mb, 2)}
            samples.append(sample)
            if not args.json:
                print(f"[{dt_str}] RSS: {rss_mb:.2f} MB ({rss_kb:.0f} KB)")
        except Exception as e:
            sys.stderr.write(f"perf_probe: 读取内存失败: {e}\n")
            break

        if time.time() + interval > end_time:
            break
        time.sleep(interval)

    if args.json:
        mb_vals = [s["rss_mb"] for s in samples] if samples else [0.0]
        print(json.dumps({
            "pid": pid,
            "samples": samples,
            "min_mb": min(mb_vals),
            "max_mb": max(mb_vals),
            "avg_mb": round(sum(mb_vals) / max(1, len(mb_vals)), 2),
        }, ensure_ascii=False, indent=2))
    return 0


def _cmd_board(args):
    url = f"http://127.0.0.1:{args.port}/api/board"
    total_seconds = args.minutes * 60.0
    interval = args.every
    end_time = time.time() + total_seconds

    records = []
    project_questions = {}  # project_id -> {"conversation": int, "file": int}
    held_empty_intervals = {}  # project_id -> list of (start_iso, end_iso)

    if not args.json:
        print(f"开始 GET {url}，总时长 {args.minutes:.1f} 分钟，间隔 {interval:.0f} 秒...")

    while True:
        t0 = time.monotonic()
        now_dt = datetime.now(timezone.utc).isoformat()
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "perf_probe"})
            with urllib.request.urlopen(req, timeout=10.0) as resp:
                raw_bytes = resp.read()
                took_ms = (time.monotonic() - t0) * 1000.0
                gzip_bytes = gzip.compress(raw_bytes, compresslevel=6)
                data = json.loads(raw_bytes.decode("utf-8"))

                # Analyze questions and held in projects
                projects = data.get("board", {}).get("projects", [])
                for p in projects:
                    pid = p.get("id") or p.get("name") or "unknown"
                    lead = p.get("lead") or {}
                    file_cnt = sum(1 for q in lead.get("questions", []) if q.get("source") == "file")
                    conv_cnt = sum(1 for q in lead.get("questions", []) if q.get("source") == "conversation")
                    project_questions[pid] = {"conversation": conv_cnt, "file": file_cnt}

                    held = lead.get("held")
                    if not held:
                        if pid not in held_empty_intervals:
                            held_empty_intervals[pid] = []
                        held_empty_intervals[pid].append(now_dt)

                records.append({
                    "time": now_dt,
                    "took_ms": round(took_ms, 2),
                    "raw_bytes": len(raw_bytes),
                    "gzip_bytes": len(gzip_bytes),
                })

                if not args.json:
                    print(f"[{now_dt}] 耗时: {took_ms:.1f}ms | 原始大小: {len(raw_bytes)} 字节 | gzip-6: {len(gzip_bytes)} 字节")
        except Exception as e:
            sys.stderr.write(f"perf_probe: GET /api/board 失败: {e}\n")

        if time.time() + interval > end_time:
            break
        time.sleep(interval)

    # Compute stats
    took_list = [r["took_ms"] for r in records]
    raw_list = [r["raw_bytes"] for r in records]
    gzip_list = [r["gzip_bytes"] for r in records]

    def _p(vals, p):
        if not vals:
            return 0.0
        s = sorted(vals)
        k = (len(s) - 1) * p
        return s[int(round(k))]

    summary = {
        "count": len(records),
        "latency_ms": {
            "p50": round(_p(took_list, 0.5), 2),
            "p90": round(_p(took_list, 0.9), 2),
            "max": round(max(took_list) if took_list else 0.0, 2),
        },
        "bytes_raw_avg": round(sum(raw_list) / max(1, len(raw_list)), 0) if raw_list else 0,
        "bytes_gzip6_avg": round(sum(gzip_list) / max(1, len(gzip_list)), 0) if gzip_list else 0,
        "project_questions": project_questions,
        "held_empty_intervals": held_empty_intervals,
    }

    if args.json:
        print(json.dumps({"summary": summary, "samples": records}, ensure_ascii=False, indent=2))
        return 0

    print("\n=== /api/board 统计汇总 ===")
    print(f"请求次数: {len(records)}")
    print(f"耗时分布: p50={summary['latency_ms']['p50']}ms, p90={summary['latency_ms']['p90']}ms, max={summary['latency_ms']['max']}ms")
    print(f"平均大小: 原始 {summary['bytes_raw_avg']:.0f} 字节, gzip-6 {summary['bytes_gzip6_avg']:.0f} 字节")
    print("\n项目题源统计（conversation 靠猜 vs file 文件）:")
    for pid, counts in project_questions.items():
        print(f"  - {pid}: conversation={counts['conversation']}, file={counts['file']}")
    print(f"\nlead.held 为空的时段记录数: {sum(len(v) for v in held_empty_intervals.values())}")
    return 0


def _parse_ts(line: str) -> float | None:
    # Match standard dates like "2026-11-14 12:00:00" or ISO "2026-11-14T12:00:00"
    m = re.search(r"(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})", line)
    if m:
        try:
            dt = datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M:%S")
            return dt.replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            pass
    return None


def _cmd_log(args):
    state_dir = Path(args.state_dir).expanduser()
    now = time.time()
    cutoff = now - (args.days * 86400.0)

    server_logs = [state_dir / "server.log.1", state_dir / "server.log"]
    sends_logs = [state_dir / "sends.jsonl.1", state_dir / "sends.jsonl"]

    herdr_timeouts = 0
    auto_notify_failures = 0
    autoresume_failures = 0

    last_ts = now
    for log_path in server_logs:
        if not log_path.exists():
            continue
        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    ts = _parse_ts(line)
                    if ts is not None:
                        last_ts = ts
                    if last_ts < cutoff:
                        continue

                    if "timed out" in line and "herdr" in line:
                        herdr_timeouts += 1
                    if "auto-notify of" in line and "failed" in line:
                        auto_notify_failures += 1
                    if "auto-wake of" in line and "failed" in line:
                        autoresume_failures += 1
        except Exception as e:
            sys.stderr.write(f"perf_probe: 读取 {log_path} 失败: {e}\n")

    daily_sends = {}
    total_sends = 0
    for send_path in sends_logs:
        if not send_path.exists():
            continue
        try:
            with open(send_path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                        at_str = record.get("at") or ""
                        ts = _parse_ts(at_str)
                        if ts is not None and ts >= cutoff:
                            day = at_str[:10]
                            daily_sends[day] = daily_sends.get(day, 0) + 1
                            total_sends += 1
                    except Exception:
                        pass
        except Exception as e:
            sys.stderr.write(f"perf_probe: 读取 {send_path} 失败: {e}\n")

    result = {
        "days": args.days,
        "herdr_timeouts": herdr_timeouts,
        "auto_notify_failures": auto_notify_failures,
        "autoresume_failures": autoresume_failures,
        "total_sends": total_sends,
        "daily_sends": daily_sends,
    }

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    print(f"=== 近 {args.days} 天日志统计（来源目录: {state_dir}） ===")
    print(f"herdr 发字超时次数: {herdr_timeouts}")
    print(f"自动通知失败次数: {auto_notify_failures}")
    print(f"额度恢复提醒失败次数: {autoresume_failures}")
    print(f"发出条数合计: {total_sends}")
    print("每天发出条数明细:")
    for day in sorted(daily_sends):
        print(f"  {day}: {daily_sends[day]} 条")
    return 0


def _cmd_profile(args):
    # Check uptime load
    try:
        load1, load5, load15 = os.getloadavg()
    except Exception:
        load1 = 0.0

    if load1 > 100.0:
        msg = f"拒绝执行：当前系统 1 分钟平均负载为 {load1:.1f}，超过 100 阈值（cProfile 会显著放大耗时）。"
        sys.stderr.write(f"perf_probe: {msg}\n")
        return 1

    state_copy = Path(args.state_copy).resolve()
    if not state_copy.exists():
        sys.stderr.write(f"perf_probe: 副本目录不存在: {state_copy}\n")
        return 1

    port = args.port
    seconds = args.seconds

    env = os.environ.copy()
    env["ORCBOARD_READONLY"] = "1"
    env["ORCBOARD_STATE"] = str(state_copy / "state.json")
    env["ORCBOARD_REMOTE_CONFIG"] = str(state_copy / "remote.json")
    env["ORCBOARD_PORT"] = str(port)
    env["ORCBOARD_PROFILE_SECONDS"] = str(seconds)

    if not args.json:
        print(f"在端口 {port} 启动只读实例进行剖析（时长 {seconds} 秒，负载 {load1:.1f} <= 100）...")

    server_py = Path(__file__).resolve().parent.parent / "server.py"
    proc = subprocess.Popen(
        [sys.executable, str(server_py)],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    try:
        # Wait for server to boot
        time.sleep(1.0)
        start_wait = time.time()
        while time.time() - start_wait < seconds:
            # Trigger periodic board GET to feed the profiler
            try:
                req = urllib.request.Request(f"http://127.0.0.1:{port}/api/board")
                with urllib.request.urlopen(req, timeout=2.0) as resp:
                    resp.read()
            except Exception:
                pass
            time.sleep(2.0)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5.0)
        except Exception:
            proc.kill()

    # Look for profile-*.pstats
    pstats_files = sorted(state_copy.glob("profile-*.pstats"))
    if not pstats_files:
        sys.stderr.write(f"perf_probe: 未在 {state_copy} 找到生成的 profile-*.pstats 文件\n")
        return 1

    results = {}
    for pf in pstats_files:
        target = pf.stem.replace("profile-", "")
        try:
            st = pstats.Stats(str(pf))
            st.sort_stats("cumulative")
            # st.stats is {(filename, lineno, funcname): (cc, nc, tt, ct, callers)}
            top_list = []
            for func_info, stat in list(st.stats.items())[:20]:
                fn, ln, name = func_info
                cc, nc, tt, ct, callers = stat
                top_list.append({
                    "function": f"{fn}:{ln}({name})",
                    "cumtime": round(ct, 4),
                    "tottime": round(tt, 4),
                    "calls": nc,
                })
            # sort by cumtime desc
            top_list.sort(key=lambda x: x["cumtime"], reverse=True)
            results[target] = top_list[:20]
        except Exception as e:
            sys.stderr.write(f"perf_probe: 解析 {pf} 失败: {e}\n")

    if args.json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
        return 0

    print("\n=== cProfile 剖析结果（累计耗时前 20 的函数） ===")
    for target, funcs in results.items():
        print(f"\n--- 线程 / 接口: {target} ---")
        print(f"{'Function':<60} {'CumTime(s)':>12} {'TotTime(s)':>12} {'Calls':>8}")
        print("-" * 94)
        for f in funcs:
            func_name = f["function"]
            if len(func_name) > 58:
                func_name = "..." + func_name[-55:]
            print(f"{func_name:<60} {f['cumtime']:>12.4f} {f['tottime']:>12.4f} {f['calls']:>8}")

    return 0


def main(argv=None):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--json", action="store_true", help="Output results in JSON format")

    parser = argparse.ArgumentParser(description="Performance probe tool for orcboard", parents=[common])
    subparsers = parser.add_subparsers(dest="command", required=True)

    # threads
    p_threads = subparsers.add_parser("threads", help="List CPU usage per thread from /api/perf", parents=[common])
    p_threads.add_argument("--port", type=int, default=7788, help="Port of orcboard (default: 7788)")

    # spawns
    p_spawns = subparsers.add_parser("spawns", help="Subprocess spawn statistics from /api/perf", parents=[common])
    p_spawns.add_argument("--port", type=int, default=7788, help="Port of orcboard (default: 7788)")

    # memory
    p_mem = subparsers.add_parser("memory", help="Track process RSS memory usage", parents=[common])
    p_mem.add_argument("--pid", type=int, help="Target process PID")
    p_mem.add_argument("--port", type=int, default=7788, help="Port to look up PID (default: 7788)")
    p_mem.add_argument("--minutes", type=float, default=120.0, help="Total minutes to monitor (default: 120)")
    p_mem.add_argument("--every", type=float, default=300.0, help="Sampling interval in seconds (default: 300)")

    # board
    p_board = subparsers.add_parser("board", help="Benchmark GET /api/board metrics", parents=[common])
    p_board.add_argument("--port", type=int, default=7788, help="Port of orcboard (default: 7788)")
    p_board.add_argument("--minutes", type=float, default=1.0, help="Total minutes to run (default: 1)")
    p_board.add_argument("--every", type=float, default=2.0, help="Interval in seconds (default: 2)")

    # log
    p_log = subparsers.add_parser("log", help="Analyze recent timeouts and send metrics from logs", parents=[common])
    p_log.add_argument("--state-dir", default="~/.local/state/orcboard", help="State directory with logs")
    p_log.add_argument("--days", type=int, default=7, help="Number of past days to inspect (default: 7)")

    # profile
    p_prof = subparsers.add_parser("profile", help="Run cProfile profiling on a read-only instance", parents=[common])
    p_prof.add_argument("--state-copy", required=True, help="Path to state copy directory")
    p_prof.add_argument("--seconds", type=int, default=300, help="Profiling duration in seconds (default: 300)")
    p_prof.add_argument("--port", type=int, default=7790, help="Port for read-only instance (default: 7790)")

    args = parser.parse_args(argv)

    handlers = {
        "threads": _cmd_threads,
        "spawns": _cmd_spawns,
        "memory": _cmd_memory,
        "board": _cmd_board,
        "log": _cmd_log,
        "profile": _cmd_profile,
    }

    handler = handlers.get(args.command)
    if not handler:
        parser.print_help()
        return 1

    return handler(args)


if __name__ == "__main__":
    sys.exit(main() or 0)
