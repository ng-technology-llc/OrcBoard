"""Performance recording and metrics collection for orcboard.

Tracks per-thread CPU and wall time per round, subprocess spawns, HTTP request
latencies, and stage timings for /api/board.
"""

import atexit
import builtins
from collections import deque
from contextlib import contextmanager
import cProfile
import logging
import math
import os
import pstats
import sys
import threading
import time

import common.beats as beats

_round = builtins.round

LOG = logging.getLogger(__name__)

# Retention limits: 3 hours in 1-minute buckets, up to 500 recent rounds
RETENTION_SECONDS = 3 * 3600
BUCKET_SECONDS = 60
MAX_RECENT_ROUNDS = 500

SUBCOMMAND_TOOLS = {"gh", "herdr", "git", "docker", "pnpm", "npm", "cargo", "launchctl", "brew"}


def _normalize_thread_name(name: str) -> str:
    if not name or name.startswith("Thread-"):
        return "unnamed"
    return name


def _percentile(vals, p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    k = (len(s) - 1) * p
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return float(s[int(k)])
    return float(s[f] * (c - k) + s[c] * (k - f))


def _extract_command(args) -> str:
    """Extract command name x subcommand without leaking sensitive arguments."""
    if not args:
        return "unknown"
    executable, cmd_args, cwd, env = args
    raw_cmd = []
    if isinstance(cmd_args, (list, tuple)):
        raw_cmd = [os.fsdecode(x) if isinstance(x, (bytes, bytearray)) else str(x) for x in cmd_args]
    elif isinstance(cmd_args, (str, bytes, bytearray)):
        s = os.fsdecode(cmd_args) if isinstance(cmd_args, (bytes, bytearray)) else str(cmd_args)
        raw_cmd = s.split()

    if not raw_cmd:
        base = os.path.basename(executable or "unknown")
        return base

    prog = os.path.basename(raw_cmd[0])
    if prog in SUBCOMMAND_TOOLS:
        subcmd = None
        i = 1
        while i < len(raw_cmd):
            arg = raw_cmd[i]
            if arg in ("-C", "-c", "--git-dir", "--work-tree"):
                i += 2
                continue
            if arg.startswith("-"):
                i += 1
                continue
            subcmd = arg
            break
        if subcmd:
            return f"{prog} {subcmd}"
        return prog
    return prog


class PerfRecorder:
    def __init__(self):
        self.lock = threading.Lock()
        self.profile_lock = threading.Lock()
        self.threads = {}  # name -> {"total_rounds": int, "total_cpu": float, "total_wall": float, "rounds": deque, "buckets": dict}
        self.spawns_by_minute = {}  # minute_ts -> { (thread, cmd): count }
        self.requests = {}  # path -> {"count": int, "durations": deque, "total_wall": float, "total_cpu": float}
        self.stages = {}  # stage_name -> {"count": int, "durations": deque}

        # Profiling state
        self.profile_active = False
        self.profile_seconds = 0.0
        self.profile_start_mono = 0.0
        self.profile_state_dir = None
        self.profilers = {}  # target -> cProfile.Profile
        self.profile_dumped = False
        self.profile_timer = None

    def reset(self):
        with self.lock:
            if self.profile_timer is not None:
                try:
                    self.profile_timer.cancel()
                except Exception:
                    pass
                self.profile_timer = None
            self.threads.clear()
            self.spawns_by_minute.clear()
            self.requests.clear()
            self.stages.clear()
            self.profile_active = False
            self.profilers.clear()
            self.profile_dumped = False
        if self.profile_lock.locked():
            try:
                self.profile_lock.release()
            except RuntimeError:
                pass

    def init_profile(self, seconds: float, state_dir: str):
        with self.lock:
            if self.profile_timer is not None:
                try:
                    self.profile_timer.cancel()
                except Exception:
                    pass
                self.profile_timer = None
            self.profile_active = True
            self.profile_seconds = float(seconds)
            self.profile_start_mono = time.monotonic()
            self.profile_state_dir = state_dir
            self.profilers = {}
            for name in ("poll", "watch", "board"):
                prof = cProfile.Profile()
                try:
                    prof.enable()
                    prof.disable()
                except Exception:
                    pass
                self.profilers[name] = prof
            self.profile_dumped = False

            timer = threading.Timer(self.profile_seconds, self.check_dump_profiles)
            timer.daemon = True
            timer.start()
            self.profile_timer = timer

    def get_profiler(self, target: str):
        with self.lock:
            if not self.profile_active:
                return None
            if time.monotonic() - self.profile_start_mono >= self.profile_seconds:
                self._dump_profiles_locked()
                return None
            return self.profilers.get(target)

    def acquire_profiler(self, target: str):
        if not self.profile_active:
            return None, False
        if time.monotonic() - self.profile_start_mono >= self.profile_seconds:
            self.check_dump_profiles()
            return None, False

        # Non-blocking lock to avoid delaying worker threads or requests
        if not self.profile_lock.acquire(blocking=False):
            return None, False

        try:
            if not self.profile_active or (time.monotonic() - self.profile_start_mono >= self.profile_seconds):
                self.profile_lock.release()
                self.check_dump_profiles()
                return None, False

            prof = self.profilers.get(target)
            if not prof:
                self.profile_lock.release()
                return None, False

            try:
                prof.enable()
                return prof, True
            except Exception as e:
                LOG.warning("Could not enable profiler for %s: %s", target, e)
                self.profile_lock.release()
                return None, False
        except Exception as e:
            LOG.warning("Unexpected error in acquire_profiler for %s: %s", target, e)
            try:
                self.profile_lock.release()
            except Exception:
                pass
            return None, False

    def release_profiler(self, prof):
        try:
            if prof is not None:
                try:
                    prof.disable()
                except Exception as e:
                    LOG.warning("Could not disable profiler: %s", e)
        finally:
            try:
                self.profile_lock.release()
            except RuntimeError:
                pass
            try:
                self.check_dump_profiles()
            except Exception:
                pass

    def check_dump_profiles(self):
        with self.lock:
            if self.profile_active and not self.profile_dumped:
                if time.monotonic() - self.profile_start_mono >= self.profile_seconds:
                    self._dump_profiles_locked()

    def _dump_at_exit(self):
        with self.lock:
            if self.profile_active and not self.profile_dumped:
                self._dump_profiles_locked()

    def _dump_profiles_locked(self):
        if self.profile_dumped:
            return
        self.profile_dumped = True
        self.profile_active = False
        if self.profile_timer is not None:
            try:
                self.profile_timer.cancel()
            except Exception:
                pass
            self.profile_timer = None
        if not self.profile_state_dir:
            return

        acquired = False
        try:
            acquired = self.profile_lock.acquire(timeout=2.0)
        except Exception:
            pass

        try:
            for prof in self.profilers.values():
                try:
                    prof.disable()
                except Exception:
                    pass

            os.makedirs(self.profile_state_dir, exist_ok=True)
            for target, prof in self.profilers.items():
                path = os.path.join(self.profile_state_dir, f"profile-{target}.pstats")
                try:
                    prof.dump_stats(path)
                except Exception as e:
                    LOG.warning("could not dump profile stats for %s: %s", target, e)
            # Also symlink / copy profile-board to profile-http if needed
            board_path = os.path.join(self.profile_state_dir, "profile-board.pstats")
            http_path = os.path.join(self.profile_state_dir, "profile-http.pstats")
            if os.path.exists(board_path) and not os.path.exists(http_path):
                try:
                    import shutil
                    shutil.copyfile(board_path, http_path)
                except Exception:
                    pass
        finally:
            if acquired:
                try:
                    self.profile_lock.release()
                except RuntimeError:
                    pass

    def record_round(self, name: str, cpu_sec: float, wall_sec: float):
        now_wall = time.time()
        minute_ts = int(now_wall // BUCKET_SECONDS) * BUCKET_SECONDS
        cutoff = minute_ts - RETENTION_SECONDS

        with self.lock:
            record = self.threads.get(name)
            if record is None:
                record = {
                    "total_rounds": 0,
                    "total_cpu": 0.0,
                    "total_wall": 0.0,
                    "rounds": deque(maxlen=MAX_RECENT_ROUNDS),
                    "buckets": {},
                }
                self.threads[name] = record

            record["total_rounds"] += 1
            record["total_cpu"] += cpu_sec
            record["total_wall"] += wall_sec
            record["rounds"].append(cpu_sec)
            record["buckets"][minute_ts] = record["buckets"].get(minute_ts, 0.0) + cpu_sec

            # Prune buckets older than 3 hours
            expired = [m for m in record["buckets"] if m < cutoff]
            for m in expired:
                del record["buckets"][m]

    def record_spawn(self, thread_name: str, cmd_name: str):
        now_wall = time.time()
        minute_ts = int(now_wall // BUCKET_SECONDS) * BUCKET_SECONDS
        cutoff = minute_ts - RETENTION_SECONDS

        with self.lock:
            if minute_ts not in self.spawns_by_minute:
                self.spawns_by_minute[minute_ts] = {}
            counts = self.spawns_by_minute[minute_ts]
            key = (thread_name, cmd_name)
            counts[key] = counts.get(key, 0) + 1

            # Prune old minutes
            expired = [m for m in self.spawns_by_minute if m < cutoff]
            for m in expired:
                del self.spawns_by_minute[m]

    def record_request(self, request_key: str, wall_sec: float, cpu_sec: float):
        with self.lock:
            entry = self.requests.get(request_key)
            if entry is None:
                entry = {
                    "count": 0,
                    "durations": deque(maxlen=MAX_RECENT_ROUNDS),
                    "total_wall": 0.0,
                    "total_cpu": 0.0,
                }
                self.requests[request_key] = entry
            entry["count"] += 1
            entry["total_wall"] += wall_sec
            entry["total_cpu"] += cpu_sec
            entry["durations"].append(wall_sec)

    def record_stage(self, stage_name: str, duration_sec: float):
        with self.lock:
            entry = self.stages.get(stage_name)
            if entry is None:
                entry = {
                    "count": 0,
                    "durations": deque(maxlen=MAX_RECENT_ROUNDS),
                }
                self.stages[stage_name] = entry
            entry["count"] += 1
            entry["durations"].append(duration_sec)

    def snapshot(self) -> dict:
        self.check_dump_profiles()

        with self.lock:
            threads_snap = {}
            for name, rec in self.threads.items():
                rounds_list = list(rec["rounds"])
                med = _percentile(rounds_list, 0.5)
                p90 = _percentile(rounds_list, 0.9)
                max_c = max(rounds_list) if rounds_list else 0.0
                buckets = dict(rec["buckets"])
                # Calculate average per-minute CPU
                per_min_avg = (sum(buckets.values()) / max(1, len(buckets))) if buckets else 0.0
                threads_snap[name] = {
                    "rounds": rec["total_rounds"],
                    "cpu_seconds_total": _round(rec["total_cpu"], 6),
                    "wall_seconds_total": _round(rec["total_wall"], 6),
                    "median_cpu_seconds": _round(med, 6),
                    "p90_cpu_seconds": _round(p90, 6),
                    "max_cpu_seconds": _round(max_c, 6),
                    "per_minute_cpu": {str(k): _round(v, 6) for k, v in sorted(buckets.items())},
                    "cpu_per_minute": _round(per_min_avg, 6),
                }

            # Spawns summary
            spawns_by_minute_snap = {}
            command_totals = {}
            thread_command_totals = {}
            for minute_ts, counts in sorted(self.spawns_by_minute.items()):
                m_list = []
                for (th, cmd), cnt in counts.items():
                    m_list.append({"thread": th, "command": cmd, "count": cnt})
                    command_totals[cmd] = command_totals.get(cmd, 0) + cnt
                    tk = f"{th} {cmd}"
                    thread_command_totals[tk] = thread_command_totals.get(tk, 0) + cnt
                spawns_by_minute_snap[str(minute_ts)] = m_list

            spawns_snap = {
                "by_minute": spawns_by_minute_snap,
                "commands": command_totals,
                "by_thread_command": thread_command_totals,
            }

            # Requests summary
            req_snap = {}
            for key, rec in self.requests.items():
                durations = list(rec["durations"])
                med = _percentile(durations, 0.5)
                p90 = _percentile(durations, 0.9)
                max_d = max(durations) if durations else 0.0
                req_snap[key] = {
                    "count": rec["count"],
                    "median_seconds": _round(med, 6),
                    "p90_seconds": _round(p90, 6),
                    "max_seconds": _round(max_d, 6),
                    "total_wall_seconds": _round(rec["total_wall"], 6),
                    "total_cpu_seconds": _round(rec["total_cpu"], 6),
                }

            # Stages summary (such as /api/board 3 stages)
            stages_snap = {}
            for name, rec in self.stages.items():
                durations = list(rec["durations"])
                med = _percentile(durations, 0.5)
                p90 = _percentile(durations, 0.9)
                max_d = max(durations) if durations else 0.0
                stages_snap[name] = {
                    "count": rec["count"],
                    "median_seconds": _round(med, 6),
                    "p90_seconds": _round(p90, 6),
                    "max_seconds": _round(max_d, 6),
                }

            # If board stages are recorded, embed into board request info as well
            board_stages = {
                k: v for k, v in stages_snap.items()
                if k in ("lock_wait", "payload_build", "serialize")
            }
            if "GET /api/board" in req_snap and board_stages:
                req_snap["GET /api/board"]["stages"] = board_stages

            return {
                "threads": threads_snap,
                "spawns": spawns_snap,
                "requests": req_snap,
                "board_stages": board_stages,
            }


_RECORDER = PerfRecorder()


def get_recorder() -> PerfRecorder:
    return _RECORDER


def reset():
    _RECORDER.reset()


def init_profile(seconds: float, state_dir: str):
    _RECORDER.init_profile(seconds, state_dir)


def record_stage(stage_name: str, duration_sec: float):
    _RECORDER.record_stage(stage_name, duration_sec)


@contextmanager
def stage(stage_name: str):
    t0 = time.monotonic()
    try:
        yield
    finally:
        _RECORDER.record_stage(stage_name, time.monotonic() - t0)


@contextmanager
def round(name: str = None, request: str = None):
    """Context manager measuring thread CPU and wall time for one round."""
    thread_name = _normalize_thread_name(name or threading.current_thread().name)
    prof = None
    lock_acquired = False
    if _RECORDER.profile_active:
        target = None
        if thread_name in ("poll", "watch"):
            target = thread_name
        elif request and request.startswith("GET /api/board"):
            target = "board"

        if target:
            prof, lock_acquired = _RECORDER.acquire_profiler(target)

    start_cpu = time.thread_time()
    start_mono = time.monotonic()
    if thread_name != "http":
        beats.begin(thread_name)
    try:
        yield
    finally:
        if thread_name != "http":
            beats.end(thread_name)
        end_cpu = time.thread_time()
        end_mono = time.monotonic()
        if lock_acquired:
            _RECORDER.release_profiler(prof)

        cpu_sec = max(0.0, end_cpu - start_cpu)
        wall_sec = max(0.0, end_mono - start_mono)
        _RECORDER.record_round(thread_name, cpu_sec, wall_sec)
        if request:
            _RECORDER.record_request(request, wall_sec, cpu_sec)


@contextmanager
def round_request(method: str, path: str):
    """Context manager for HTTP requests, recorded under thread 'http' and request path."""
    clean_path = path.split("?")[0]
    request_key = f"{method} {clean_path}"
    with round("http", request=request_key):
        yield


def snapshot() -> dict:
    return _RECORDER.snapshot()


def _audit_hook(event: str, args: tuple):
    if event == "subprocess.Popen":
        try:
            cmd = _extract_command(args)
            t_name = _normalize_thread_name(threading.current_thread().name)
            _RECORDER.record_spawn(t_name, cmd)
        except Exception:
            pass


_HOOK_INSTALLED = False


def install_hook():
    global _HOOK_INSTALLED
    if not _HOOK_INSTALLED:
        try:
            sys.addaudithook(_audit_hook)
        except (RuntimeError, AttributeError):
            pass
        _HOOK_INSTALLED = True


install_hook()
atexit.register(_RECORDER._dump_at_exit)
