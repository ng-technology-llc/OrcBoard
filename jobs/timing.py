"""Timing constants and log formatters."""

import os
import time

POLL_SECONDS = 2

# Timing lines in server.log (#630): a slow collection or poll is visible there with the machine's load beside it.
COLLECT_LOG_SECONDS = 60  # a collection round is logged when it is the first one or took longer than this
TICK_LOG_SECONDS = 10  # a fast-poll round is logged when it took longer than this
_clock = time.monotonic  # what the timing lines measure durations with; a test swaps in its own clock


def _load_text():
    try:
        return "/".join(f"{x:.1f}" for x in os.getloadavg())
    except OSError:
        return "?"


def _secs(seconds):
    return f"{seconds:.1f}s" if seconds < 10 else f"{seconds:.0f}s"


def log_timing(text):
    """One timing line in server.log, which is this process's stdout under launchd and `orcboard start` alike.

    The local time comes first and the load averages last, so a slow round says at once whether the machine was busy
    or the board itself got slower (#630)."""
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text} load={_load_text()}", flush=True)


def start_line():
    """The line main() writes first: a launchd restart leaves no `--- start` mark of orcboard's own (#630)."""
    return f"--- server start {time.strftime('%Y-%m-%d %H:%M:%S')} pid={os.getpid()} load={_load_text()}"


def collect_line(round_no, total, wait_lock, publish, timing):
    """`collect round#1 total=972s wait_lock=14s agents=497s(first_reads=75/870MB) ... publish=0.2s` (#630)."""
    parts = [f"collect round#{round_no}", f"total={_secs(total)}", f"wait_lock={_secs(wait_lock)}"]
    for step, seconds in (timing or {}).items():
        if step in ("first_reads", "first_read_bytes") or not isinstance(seconds, (int, float)):
            continue
        part = f"{step}={_secs(seconds)}"
        if step == "agents":
            megabytes = (timing.get("first_read_bytes") or 0) / 1e6
            part += f"(first_reads={timing.get('first_reads') or 0}/{megabytes:.0f}MB)"
        parts.append(part)
    parts.append(f"publish={_secs(publish)}")
    return " ".join(parts)


def tick_line(total, stats, failed=False):
    """`tick 152s lock_held=47s refresh_model=75 agents/140s` for a slow fast-poll round (#630)."""
    parts = [f"tick {_secs(total)}"]
    if stats:
        lock_part = f"lock_held={_secs(stats['lock_held'])}"
        stages = stats.get("lock_stages")
        if stages and isinstance(stages, dict):
            stage_strs = [f"{k}={_secs(v)}" for k, v in stages.items()]
            lock_part += f"({','.join(stage_strs)})"
        parts.append(lock_part)
        parts.append(f"refresh_model={stats['refresh_model']} agents/{_secs(stats['refresh_seconds'])}")
    if failed:
        parts.append("failed")
    return " ".join(parts)

_exported = (POLL_SECONDS, COLLECT_LOG_SECONDS, TICK_LOG_SECONDS, _clock, _load_text, _secs, log_timing, start_line, collect_line, tick_line)
