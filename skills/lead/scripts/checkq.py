#!/usr/bin/env python3
"""Run a heavy check through the machine-wide admission queue (#884).

    checkq.py run [--project P] [--priority work|merge] [--mem-gb X] [--cores Y]
                  [--budget-mem-gb X] [--budget-cores Y] [--timeout-min M] -- <command...>
    checkq.py status [--scan]
    checkq.py report [--hours H]

`run` exits with the command's exit code (or 124 on timeout). Admission counts the reserved
cores and memory of admitted checks (reclaiming excess memory reservation
by measured peak RSS after 5 minutes; one check counts at most 4 cores, #1040);
small checks run whenever they fit.
Every run, queued or not, appends one record to runs.jsonl.
`status` and `report` only read: they write no file and signal no process.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import math
import os
import re
import resource
import signal
import statistics
import subprocess
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator, Optional

# capacity.py and roles.py sit beside this file; put this directory first so the
# imports work even when this file is loaded by path from another directory.
_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)
import capacity  # noqa: E402
import roles  # noqa: E402


POLL_SECONDS = 2.0
SAMPLE_SECONDS = 5.0
WAIT_LOG_SECONDS = 60.0
WAITER_STALE_SECONDS = 120
WORK_STARVATION_SECONDS = 20 * 60
STARVATION_SECONDS = WORK_STARVATION_SECONDS
MEASURED_AGE_SECONDS = 5 * 60
MEASURED_MULTIPLIER = 1.5
MEASURED_FLOOR_GB = 0.5
NONRECLAIM_LIMIT_RATIO = 0.75
SMALL_CHECK_MEM_GB = 0.5
SMALL_CHECK_CORES = 1.0
# #1040: one check counts at most this many cores against the
# core budget. Estimates above it (for example npm run check at 7-8 cores) still run
# when the budget has room for 4; the memory rules and the total budget are unchanged.
MAX_COUNTED_CORES = 4.0
# #1047: a check runs ten nice steps below the lead that started it,
# and never past 19. Only the check process tree is niced; the lead's own process is not changed.
CHECK_NICE_STEP = 10
CHECK_NICE_MAX = 19
LOW_USE_MINUTES = 15
LOW_USE_RATIO = 0.10
LOCK_WAIT_SECONDS = 10
ESTIMATE_RUNS = 20
FAMILY_MIN_RAN_S = 10.0  # ignore runs under two 5s sample intervals whose peak RSS is startup-only
FAMILY_SOURCE = "family"
TAIL_BYTES = 4 * 1024 * 1024
RECEIPT_DAYS = 7
SWAP_CALIBRATION_LIMIT = 50
HELD_ENV = "LEAD_CHECKQ_HELD"
BUDGET_ENV = "LEAD_CHECKQ_BUDGET"
TIMEOUT_ENV = "CHECKQ_TIMEOUT_MIN"
DEFAULT_TIMEOUT_MIN = 45.0
TIMEOUT_EXIT = 124
TIMEOUT_GRACE_SECONDS = 10.0
TIMEOUT_KILL_WAIT_SECONDS = 5.0
# #2124: on Linux (no hw.* sysctl keys, no vm_stat) the machine is read from this file instead.
MEMINFO_ENV = "LEAD_CHECKQ_MEMINFO"
MEMINFO_DEFAULT = "/proc/meminfo"
KIB = 1024
GIB = 1024 ** 3
# #2629: a check's containers run under the docker daemon, not under the check's process tree.
# Their cgroup is read from this root (default /sys/fs/cgroup); docker stats is the fallback.
CGROUP_ENV = "LEAD_CHECKQ_CGROUP_ROOT"
CGROUP_DEFAULT = "/sys/fs/cgroup"
DOCKER_TIMEOUT_SECONDS = 5.0
CONTAINER_START_SLACK_SECONDS = 2.0
CONTAINER_CMD_RE = re.compile(r"(?:^|[\s/])docker\s+(?:container\s+)?run(?:\s|$)|pw-linux\.sh")
CMD_KEY_LIMIT = 200
STATUS_CMD_CHARS = 80
REPORT_CMD_CHARS = 60
MIN_BAND_RUNS = 3  # a command needs this many runs before report summarizes it
CORE_BAND_MIN = 5  # runs in each of the lt50 and ge80 bands before the cores rule speaks
OVER_ESTIMATE = 1.25  # a peak this far above the estimate counts as over_est
SWAP_CALIBRATION_LIMIT = 50  # memory-down needs swap at or below this
SWAP_UP_LIMIT = 80  # swap above this raises reserve_system_gb by SWAP_STEP_GB
SWAP_STEP_GB = 8
MEMORY_DOWN_MARGIN_GB = 8  # memory-down needs p95 this far under reserve_system + reserve_sessions
CORES_UP_RATIO = 1.3
CORES_DOWN_RATIO = 1.1
WAIT_P90_CORES_SECONDS = 600
HEAVY_PATTERNS = (
    "vitest",
    "jest",
    "playwright",
    "pytest",
    "-m unittest",
    "validate_all.py",
    "tsc",
    "next build",
    "vite build",
    "astro build",
)
BANDS = ("lt50", "50-80", "ge80")
NO_FLAGS = argparse.Namespace(budget_mem_gb=None, budget_cores=None)
SHELL_WRAPPER_RE = re.compile(r"^(?:(?:/usr)?/bin/)?(?:sh|bash|zsh)\s+-[A-Za-z]*c\s+(.+)$")
ENV_BIN_RE = re.compile(r"^(?:/usr/bin/)?env(?:\s+(.*))?$")
ENV_VAR_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=(?:\"[^\"]*\"|'[^']*'|\S*)(?:\s+(.*))?$")
CD_PREFIX_RE = re.compile(r"^cd\s+(?:'[^']*'|\"[^\"]*\"|\S+)\s*(?:&&|;)\s*(.+)$")
PS_SECONDS_RE = re.compile(r"\d+(?:\.\d+)?")
ENV_VALUE_FLAGS = frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"})
RUNNER_TOOLS = frozenset({"npx", "pnpm", "npm", "uv"})
RUNNER_VERBS = frozenset({"run", "exec"})
RUNNER_SUBVERBS = frozenset({"run", "exec", "test"})


class Unknown(Exception):
    """The queue cannot be used; the command runs unqueued."""


# ---------------------------------------------------------------- paths and files


def checkq_dir() -> Path:
    return capacity.state_dir() / "checkq"


def queue_path() -> Path:
    return checkq_dir() / "queue.json"


def queue_lock_path() -> Path:
    return checkq_dir() / "queue.lock"


def holders_dir() -> Path:
    return checkq_dir() / "holders"


def runs_path() -> Path:
    return checkq_dir() / "runs.jsonl"


def ensure_dirs() -> None:
    checkq_dir().mkdir(mode=0o700, parents=True, exist_ok=True)
    holders_dir().mkdir(mode=0o700, exist_ok=True)


def read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def write_json_atomic(path: Path, data: Any) -> None:
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, path)


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def parse_time(text: Any) -> Optional[datetime]:
    if isinstance(text, datetime):
        return text if text.tzinfo else text.replace(tzinfo=timezone.utc)
    if is_number(text):
        try:
            return datetime.fromtimestamp(float(text), tz=timezone.utc)
        except (ValueError, OSError, OverflowError):
            return None
    try:
        moment = datetime.fromisoformat(str(text))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def minutes_since(text: Any, now: datetime) -> int:
    moment = parse_time(text)
    return 0 if moment is None else max(0, int((now - moment).total_seconds() // 60))


def read_queue() -> list[dict[str, Any]]:
    data = read_json(queue_path(), [])
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict) and is_number(item.get("pid"))]


def write_queue(queue: list[dict[str, Any]]) -> None:
    write_json_atomic(queue_path(), queue)


@contextlib.contextmanager
def locked(path: Path, timeout: float) -> Iterator[None]:
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Unknown(f"{path.name} busy for {timeout:g}s")
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def run_text(args: list[str], timeout: float = 10.0) -> Optional[str]:
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


# ---------------------------------------------------------------- budget


def load_check_budget() -> Optional[dict[str, Any]]:
    """The merged check_budget object, or None when the role table sets it to null."""
    try:
        table, _warnings = roles.valid_table(roles.get_default_table_path())
    except roles.TableError as error:
        raise Unknown("; ".join(error.problems)) from error
    budget = table.get("check_budget")
    return budget if isinstance(budget, dict) else None


def meminfo_path() -> str:
    return os.environ.get(MEMINFO_ENV) or MEMINFO_DEFAULT


def meminfo_kib() -> dict[str, int]:
    """Fields of the Linux meminfo file in KiB (its "kB" is KiB); empty when it cannot be read."""
    try:
        text = Path(meminfo_path()).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    values: dict[str, int] = {}
    for line in text.splitlines():
        name, _, rest = line.partition(":")
        parts = rest.split()
        if parts and parts[0].isdigit():
            values[name.strip()] = int(parts[0])
    return values


def sysctl_values() -> tuple[int, int]:
    """(memory bytes, cores): macOS sysctl first, then the Linux meminfo file and os.cpu_count()."""
    text = run_text(["sysctl", "-n", "hw.memsize", "hw.ncpu"])
    if text is not None:
        parts = text.split()
        try:
            return int(parts[0]), int(parts[1])
        except (IndexError, ValueError) as error:
            raise Unknown("sysctl output unreadable") from error
    total_kib = meminfo_kib().get("MemTotal")
    ncpu = os.cpu_count()
    if not total_kib or not ncpu:
        raise Unknown(f"sysctl cannot read hw.memsize hw.ncpu; {meminfo_path()} MemTotal or cpu count unreadable")
    return total_kib * KIB, int(ncpu)


def parse_budget_env(text: Optional[str]) -> tuple[Optional[float], Optional[float]]:
    values: dict[str, float] = {}
    for part in (text or "").split(","):
        name, _, number = part.partition("=")
        try:
            values[name.strip()] = float(number)
        except ValueError:
            continue
    return values.get("mem_gb"), values.get("cores")


def resolve_budget(
    options: argparse.Namespace, table_budget: Optional[dict[str, Any]]
) -> tuple[Optional[float], Optional[float]]:
    """Machine budget as (memory GB, cores). None where nothing sets it."""
    mem, cores = options.budget_mem_gb, options.budget_cores
    env_mem, env_cores = parse_budget_env(os.environ.get(BUDGET_ENV))
    if mem is None:
        mem = env_mem
    if cores is None:
        cores = env_cores
    if mem is not None and cores is not None:
        return mem, cores
    if table_budget is None:
        return mem, cores
    memsize, ncpu = sysctl_values()
    memsize_gb = memsize / GIB
    if mem is None:
        mem = max(
            0.0,
            memsize_gb
            - table_budget["reserve_system_gb"]
            - table_budget["reserve_sessions_gb"]
            - memsize_gb * table_budget["reserve_cache_pct"] / 100,
        )
    if cores is None:
        cores = max(0.0, ncpu - table_budget["reserve_cores"])
    return mem, cores


# ---------------------------------------------------------------- estimates


def project_name(cwd: str, explicit: Optional[str]) -> str:
    if explicit:
        return explicit
    text = run_text(
        ["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"]
    )
    if text and text.strip():
        return Path(text.strip()).parent.name or Path(cwd).name
    return Path(cwd).name or "unknown"


def _strip_cwd(cmd_text: str, cwd: Optional[str] = None) -> str:
    if cwd:
        prefixes = [cwd]
        if cwd.startswith("/private/"):
            prefixes.append(cwd[len("/private"):])
        elif cwd.startswith("/var/"):
            prefixes.append("/private" + cwd)
        for p in prefixes:
            prefix = p if p.endswith("/") else p + "/"
            cmd_text = cmd_text.replace(prefix, "")
    return re.sub(r"\s+", " ", cmd_text).strip()


def _normalize_python_word(word: str) -> str:
    base = os.path.basename(word.strip("'\""))
    if re.fullmatch(r"python(?:3(?:\.\d+)?)?", base):
        return "python3"
    return word


def normalize_cmd(cmd_text: str, cwd: Optional[str] = None) -> str:
    cmd_text = _strip_cwd(cmd_text, cwd)
    parts = cmd_text.split(None, 1)
    if parts:
        normalized = _normalize_python_word(parts[0])
        if normalized != parts[0]:
            cmd_text = f"{normalized} {parts[1]}" if len(parts) > 1 else normalized
    return cmd_text


def _command_text(command: list[str] | str) -> str:
    return command if isinstance(command, str) else " ".join(str(c) for c in command)


def _strip_outer_quotes(text: str) -> str:
    """Unwrap one matching outer quote pair only if it spans the entire string."""
    if len(text) < 2 or text[0] not in ("'", '"'):
        return text
    quote = text[0]
    index = 1
    while index < len(text):
        if quote == '"' and text[index] == "\\" and index + 1 < len(text):
            index += 2
            continue
        if text[index] == quote:
            return text[1:-1].strip() if index == len(text) - 1 else text
        index += 1
    return text


def _strip_outer_parens(text: str) -> str:
    """Unwrap one matching outer parenthesized subshell if it spans the entire string."""
    if len(text) < 2 or text[0] != "(":
        return text
    depth = 0
    for index, ch in enumerate(text):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return text[1:-1].strip() if index == len(text) - 1 else text
    return text


def _strip_env_prefix(rest: str) -> str:
    """Drop env flags (-u VAR, -i, etc.) and leading VAR=val assignments."""
    while rest:
        parts = rest.split(None, 1)
        token = parts[0]
        if token == "--":
            return parts[1].strip() if len(parts) > 1 else ""
        if token in ENV_VALUE_FLAGS:
            rest = parts[1].strip() if len(parts) > 1 else ""
            if rest:
                after = rest.split(None, 1)
                rest = after[1].strip() if len(after) > 1 else ""
            continue
        if token.startswith("-"):
            rest = parts[1].strip() if len(parts) > 1 else ""
            continue
        match = ENV_VAR_RE.match(rest)
        if match:
            rest = (match.group(1) or "").strip()
            continue
        break
    return rest


def unwrap_cmd(cmd_text: str, cwd: Optional[str] = None) -> str:
    """Strip outer shell -c, env/VAR=val, and leading cd <dir> && wrappers."""
    text = _strip_cwd(cmd_text, cwd)
    for _ in range(32):
        prev = text
        text = _strip_outer_parens(text)
        shell = SHELL_WRAPPER_RE.match(text)
        if shell:
            text = _strip_outer_quotes(shell.group(1).strip())
            continue
        env_match = ENV_BIN_RE.match(text)
        if env_match:
            text = _strip_env_prefix((env_match.group(1) or "").strip())
            continue
        while True:
            var_match = ENV_VAR_RE.match(text)
            if not var_match:
                break
            text = (var_match.group(1) or "").strip()
        if text != prev:
            continue
        cd_match = CD_PREFIX_RE.match(text)
        if cd_match:
            text = cd_match.group(1).strip()
            continue
        break
    return text


def family_spec(
    project: str,
    command: list[str] | str,
    cwd: Optional[str] = None,
) -> Optional[tuple[str, str, bool]]:
    """Return (project, executor, is_whole_suite) for command, or None when empty."""
    text = unwrap_cmd(_command_text(command), cwd)
    if not text:
        return None
    words = text.split()
    words[0] = _normalize_python_word(words[0])
    if words[0] == "python3" and len(words) >= 3 and words[1] == "-m":
        executor_words = 3
    elif words[0] in RUNNER_TOOLS and len(words) >= 3 and (
        words[1] in RUNNER_VERBS or words[2] in RUNNER_SUBVERBS
    ):
        executor_words = 3
    else:
        executor_words = min(len(words), 2)
    executor = " ".join(words[:executor_words])
    return project, executor, len(words) <= executor_words


def record_executor(record: dict[str, Any], project: str) -> Optional[str]:
    """Return executor name for a historical record belonging to project."""
    cmd = record.get("cmd")
    if cmd is not None:
        spec = family_spec(project, cmd, record.get("cwd"))
        return spec[1] if spec else None
    key = record.get("cmd_key")
    if isinstance(key, str) and key.startswith(f"{project} "):
        spec = family_spec(project, key[len(project) + 1:], record.get("cwd"))
        return spec[1] if spec else None
    return None


def _family_from_key(key: str) -> Optional[tuple[str, str, bool]]:
    project, sep, cmd_part = key.partition(" ")
    if not sep or not project or not cmd_part:
        return None
    return family_spec(project, cmd_part)


def cmd_key(
    project: str,
    command: list[str] | str,
    cwd: Optional[str] = None,
) -> str:
    norm = normalize_cmd(_command_text(command), cwd)
    text = re.sub(r"\s+", " ", f"{project} {norm}").strip()
    return text[:CMD_KEY_LIMIT]


def record_matches_key(record: dict[str, Any], target_key: str) -> bool:
    if record.get("cmd_key") == target_key:
        return True
    cmd = record.get("cmd")
    project = record.get("project")
    if cmd is not None and project is not None:
        return cmd_key(str(project), cmd, record.get("cwd")) == target_key
    return False


def read_runs() -> list[dict[str, Any]]:
    """Records from the last TAIL_BYTES of runs.jsonl; bad lines are skipped."""
    try:
        with runs_path().open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - TAIL_BYTES))
            data = handle.read()
    except OSError:
        return []
    lines = data.decode("utf-8", errors="replace").splitlines()
    if size > TAIL_BYTES and lines:
        lines = lines[1:]  # the first line may start mid-record
    records: list[dict[str, Any]] = []
    for line in lines:
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _estimate_cores(records: list[dict[str, Any]]) -> list[float]:
    """Use whole-tree core measurements when available; fall back to legacy cores_mean otherwise."""
    tree = [
        float(record["cores_tree_mean"])
        for record in records
        if is_number(record.get("cores_tree_mean"))
    ]
    if tree:
        return tree
    return [
        float(record["cores_mean"])
        for record in records
        if is_number(record.get("cores_mean"))
    ]


def container_record_usable(record: dict[str, Any]) -> bool:
    """A record of a command that runs containers counts only when its containers were measured (#2629)."""
    if record.get("container_measured") is False:
        return False
    text = record.get("cmd")
    if not isinstance(text, str):
        text = record.get("cmd_key")
    if isinstance(text, str) and CONTAINER_CMD_RE.search(text):
        return record.get("container_measured") is True
    return True


def estimate(
    key: str,
    mem_flag: Optional[float],
    cores_flag: Optional[float],
    table_budget: Optional[dict[str, Any]],
    records: list[dict[str, Any]],
    family: Optional[tuple[str, str, bool]] = None,
) -> tuple[Optional[float], Optional[float], str]:
    """Reserved memory and cores for one check, and where the numbers came from."""
    unseen_mem = table_budget["unseen_mem_gb"] if table_budget else None
    unseen_cores = table_budget["unseen_cores"] if table_budget else None
    history = [
        record
        for record in records
        if record_matches_key(record, key)
        and is_number(record.get("mem_peak_gb"))
        and container_record_usable(record)
    ][-ESTIMATE_RUNS:]
    family_history: list[dict[str, Any]] = []
    if not history and (mem_flag is None or cores_flag is None):
        resolved_family = family if family is not None else _family_from_key(key)
        if resolved_family is not None and not resolved_family[2]:
            target_project, target_executor, _ = resolved_family
            family_history = [
                record
                for record in records
                if record.get("project") == target_project
                and is_number(record.get("mem_peak_gb"))
                and is_number(record.get("ran_s"))
                and float(record["ran_s"]) >= FAMILY_MIN_RAN_S
                and record_executor(record, target_project) == target_executor
                and container_record_usable(record)
            ][-ESTIMATE_RUNS:]
    sources: list[str] = []
    if mem_flag is not None:
        mem: Optional[float] = mem_flag
        sources.append("flag")
    elif history:
        mem = max(float(record["mem_peak_gb"]) for record in history)
        sources.append("history")
    elif family_history:
        mem = max(float(record["mem_peak_gb"]) for record in family_history)
        sources.append(FAMILY_SOURCE)
    else:
        mem = unseen_mem
        sources.append("default")
    history_cores = _estimate_cores(history)
    family_cores = _estimate_cores(family_history)
    if cores_flag is not None:
        cores: Optional[float] = cores_flag
        sources.append("flag")
    elif history_cores:
        cores = sum(history_cores) / len(history_cores)
        sources.append("history")
    elif family_cores:
        cores = sum(family_cores) / len(family_cores)
        sources.append(FAMILY_SOURCE)
    else:
        cores = unseen_cores
        sources.append("default")
    if "default" in sources:
        source = "default"
    elif FAMILY_SOURCE in sources:
        source = FAMILY_SOURCE
    elif "history" in sources:
        source = "history"
    else:
        source = "flag"
    return mem, cores, source


# ---------------------------------------------------------------- holders and waiters


def live_holders() -> list[dict[str, Any]]:
    """Admitted checks still running. A holder whose lock is free is dead; its files go."""
    live: list[dict[str, Any]] = []
    for path in sorted(holders_dir().glob("*.json")):
        lock = path.with_suffix(".lock")
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                data = read_json(path, None)
                if isinstance(data, dict):
                    live.append(data)
                continue
            path.unlink(missing_ok=True)
            lock.unlink(missing_ok=True)
        finally:
            os.close(fd)
    return live


def nested_under_holder() -> bool:
    """True when this process runs inside a check that already holds a reservation."""
    if os.environ.get(HELD_ENV):
        return True
    holders = {
        int(path.stem)
        for path in holders_dir().glob("*.json")
        if path.stem.isdigit() and pid_alive(int(path.stem))
    }
    if not holders:
        return False
    pid = os.getppid()
    for _hop in range(64):
        if pid in holders:
            return True
        if pid <= 1:
            break
        text = run_text(["ps", "-o", "ppid=", "-p", str(pid)])
        if text is None or not text.strip().isdigit():
            break
        pid = int(text.strip())
    return False


def rank_key(
    waiter: dict[str, Any],
    holders: list[dict[str, Any]],
    now: Optional[float] = None,
) -> tuple[Any, ...]:
    if now is None:
        now = time.time()
    project_work_holders = sum(
        1
        for holder in holders
        if holder.get("project") == waiter.get("project")
        and holder.get("priority") == "work"
    )
    is_merge = waiter.get("priority") == "merge"
    enqueued_at = float(waiter.get("enqueued_at", 0.0))
    pid = int(waiter.get("pid", 0))
    if is_merge:
        return (0, project_work_holders, enqueued_at, pid)
    waited = max(0.0, now - enqueued_at)
    if waited >= WORK_STARVATION_SECONDS:
        return (1, 0, enqueued_at, pid)
    return (2, project_work_holders, enqueued_at, pid)


def withdraw(pid: int) -> None:
    try:
        with locked(queue_lock_path(), LOCK_WAIT_SECONDS):
            write_queue([item for item in read_queue() if item["pid"] != pid])
    except (Unknown, OSError):
        pass


def memory_discount_allowed() -> bool:
    """True when system memory pressure is low enough to discount reservations by measured RSS."""
    nonreclaim = vm_nonreclaim_gb()
    if nonreclaim is None:
        return False
    try:
        memsize, _ncpu = sysctl_values()
    except Unknown:
        return False
    memsize_gb = memsize / GIB
    return nonreclaim <= memsize_gb * NONRECLAIM_LIMIT_RATIO


def holder_counted_mem_gb(
    holder: dict[str, Any],
    now: Optional[datetime] = None,
    allow_discount: bool = True,
) -> float:
    """Memory counted for one holder: min(mem_gb, max(peak * 1.5, 0.5)) after 5m under memory insurance."""
    mem_gb = float(holder.get("mem_gb", 0.0))
    if not allow_discount:
        return mem_gb
    if now is None:
        now = datetime.now(timezone.utc)
    started = parse_time(holder.get("since"))
    if started is None:
        return mem_gb
    age = (now - started).total_seconds()
    if age < MEASURED_AGE_SECONDS:
        return mem_gb
    peak = holder.get("rss_gb_peak")
    if not is_number(peak):
        return mem_gb
    measured = max(float(peak) * MEASURED_MULTIPLIER, MEASURED_FLOOR_GB)
    return min(mem_gb, measured)


def total_counted_mem_gb(
    holders: list[dict[str, Any]],
    now: Optional[datetime] = None,
    allow_discount: Optional[bool] = None,
) -> float:
    """Total memory counted across all live holders."""
    if allow_discount is None:
        allow_discount = memory_discount_allowed()
    if now is None:
        now = datetime.now(timezone.utc)
    return sum(
        holder_counted_mem_gb(holder, now=now, allow_discount=allow_discount)
        for holder in holders
    )


def counted_cores(cores: Any) -> float:
    """Cores one check counts against the core budget: its estimate, at most MAX_COUNTED_CORES (#1040)."""
    return min(float(cores), MAX_COUNTED_CORES)


def is_small_check(waiter: dict[str, Any]) -> bool:
    """True when estimated memory is <= 0.5GB and cores <= 1."""
    mem = float(waiter.get("mem_gb", 0.0))
    cores = float(waiter.get("cores", 0.0))
    return mem <= SMALL_CHECK_MEM_GB + 1e-9 and cores <= SMALL_CHECK_CORES + 1e-9


def is_low_use(holder: dict[str, Any], now: datetime) -> bool:
    """True when a holder ran for at least 15m and peak RSS is less than 10% of reserved memory."""
    if minutes_since(holder.get("since"), now) < LOW_USE_MINUTES:
        return False
    peak = holder.get("rss_gb_peak")
    if not is_number(peak):
        return False
    mem_gb = holder.get("mem_gb")
    if not is_number(mem_gb) or float(mem_gb) <= 0:
        return False
    return float(peak) < float(mem_gb) * LOW_USE_RATIO


def can_admit(
    waiter: dict[str, Any],
    ranked: list[dict[str, Any]],
    holders: list[dict[str, Any]],
    budget_mem: float,
    budget_cores: float,
    now: Optional[datetime] = None,
    allow_discount: Optional[bool] = None,
) -> bool:
    """True when waiter may be admitted: head of queue or small check, and fits budget."""
    is_head = bool(ranked) and ranked[0].get("pid") == waiter.get("pid")
    if not is_head and not is_small_check(waiter):
        return False
    mem = float(waiter.get("mem_gb", 0.0))
    cores = counted_cores(waiter.get("cores", 0.0))
    counted_mem = total_counted_mem_gb(holders, now=now, allow_discount=allow_discount)
    admitted_cores = sum(counted_cores(holder.get("cores", 0.0)) for holder in holders)
    return not holders or (
        counted_mem + mem <= budget_mem + 1e-9
        and admitted_cores + cores <= budget_cores + 1e-9
    )


def admit(
    entry: dict[str, Any], budget_mem: float, budget_cores: float, waited_from: float
) -> tuple[int, float, float, list[dict[str, Any]]]:
    """Block until this check may run. Returns (holder lock fd, admitted mem, admitted cores, other holders)."""
    pid = int(entry["pid"])
    mem = float(entry["mem_gb"])
    cores = float(entry["cores"])
    with locked(queue_lock_path(), LOCK_WAIT_SECONDS):
        write_queue([item for item in read_queue() if item["pid"] != pid] + [entry])
    last_log: Optional[float] = None
    try:
        while True:
            with locked(queue_lock_path(), LOCK_WAIT_SECONDS):
                now = time.time()
                holders = live_holders()
                waiters = [
                    item
                    for item in read_queue()
                    if item["pid"] != pid
                    and pid_alive(int(item["pid"]))
                    and now - float(item.get("last_seen", 0.0)) <= WAITER_STALE_SECONDS
                ]
                entry["last_seen"] = now
                waiters.append(entry)
                ranked = sorted(waiters, key=lambda item: rank_key(item, holders, now))
                admitted_mem = sum(float(holder.get("mem_gb", 0.0)) for holder in holders)
                admitted_cores = sum(float(holder.get("cores", 0.0)) for holder in holders)
                counted_admitted_cores = sum(counted_cores(holder.get("cores", 0.0)) for holder in holders)
                now_dt = datetime.now(timezone.utc)
                if can_admit(entry, ranked, holders, budget_mem, budget_cores, now=now_dt):
                    fd = register_holder(entry)
                    write_queue([item for item in waiters if item["pid"] != pid])
                    return (
                        fd,
                        admitted_mem + mem,
                        admitted_cores + cores,
                        holders,
                    )
                write_queue(waiters)
                rank = [item["pid"] for item in ranked].index(pid) + 1
            waited = time.monotonic() - waited_from
            if last_log is None or time.monotonic() - last_log >= WAIT_LOG_SECONDS:
                last_log = time.monotonic()
                print(
                    f"checkq: waiting rank={rank}/{len(ranked)} "
                    f"mem={admitted_mem:.2f}/{budget_mem:.2f}GB "
                    f"cores={counted_admitted_cores:.2f}/{budget_cores:.2f} "
                    f"need={mem:.2f}GB/{counted_cores(cores):.2f} waited={int(waited // 60)}m",
                    file=sys.stderr,
                )
            time.sleep(POLL_SECONDS)
    except BaseException:
        withdraw(pid)
        raise


def register_holder(entry: dict[str, Any]) -> int:
    """Write this check's holder record and keep its lock; the caller holds queue.lock."""
    pid = int(entry["pid"])
    holder: dict[str, Any] = {
        "pid": pid,
        "project": entry["project"],
        "priority": entry["priority"],
        "cmd": entry["cmd"],
        "cwd": entry["cwd"],
        "since": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "mem_gb": entry["mem_gb"],
        "cores": entry["cores"],
        "rss_gb_now": 0,
    }
    if is_number(entry.get("timeout_min")) and float(entry["timeout_min"]) > 0:
        holder["timeout_min"] = float(entry["timeout_min"])
    fd = os.open(holders_dir() / f"{pid}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BaseException:
        os.close(fd)
        raise
    write_json_atomic(holders_dir() / f"{pid}.json", holder)
    return fd


def release(pid: int, fd: int) -> None:
    try:
        with locked(queue_lock_path(), LOCK_WAIT_SECONDS):
            (holders_dir() / f"{pid}.json").unlink(missing_ok=True)
            (holders_dir() / f"{pid}.lock").unlink(missing_ok=True)
    except (Unknown, OSError):
        pass  # the next live_holders() pass finds the free lock and removes the files
    finally:
        os.close(fd)


# ---------------------------------------------------------------- measurement


def parse_ps_cpu_seconds(text: str) -> Optional[float]:
    """Parse ps `time` column: Linux `[DD-]HH:MM:SS` or macOS `MM:SS.cc`."""
    raw = text.strip()
    if not raw:
        return None
    days = 0
    if "-" in raw:
        day_part, raw = raw.split("-", 1)
        if not day_part.isdigit():
            return None
        days = int(day_part)
    parts = raw.split(":")
    if len(parts) == 2:
        minutes_s, sec_s = parts
        if not minutes_s.isdigit() or not PS_SECONDS_RE.fullmatch(sec_s):
            return None
        return days * 86400 + int(minutes_s) * 60 + float(sec_s)
    if len(parts) == 3:
        hours_s, minutes_s, sec_s = parts
        if not (hours_s.isdigit() and minutes_s.isdigit() and PS_SECONDS_RE.fullmatch(sec_s)):
            return None
        return days * 86400 + int(hours_s) * 3600 + int(minutes_s) * 60 + float(sec_s)
    return None


def process_rss_gb(
    root: int,
    cpu_samples: Optional[dict[int, float]] = None,
    tree_pids: Optional[set[int]] = None,
) -> Optional[float]:
    """Resident memory (and optional per-pid cumulative CPU seconds and pids) of root and all descendants."""
    text = run_text(["ps", "-A", "-o", "pid=,ppid=,rss=,time="], timeout=20.0)
    if text is None:
        return None
    children: dict[int, list[int]] = defaultdict(list)
    rss_kb: dict[int, int] = {}
    cpu_sec: dict[int, float] = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 3 or not (parts[0].isdigit() and parts[1].isdigit()):
            continue
        pid, ppid = int(parts[0]), int(parts[1])
        children[ppid].append(pid)
        if parts[2].isdigit():
            rss_kb[pid] = int(parts[2])
        if cpu_samples is not None and len(parts) >= 4:
            parsed = parse_ps_cpu_seconds(parts[3])
            if parsed is not None:
                cpu_sec[pid] = parsed
    total = 0
    stack = [root]
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        if tree_pids is not None and (current == root or current in rss_kb):
            tree_pids.add(current)
        total += rss_kb.get(current, 0)
        if cpu_samples is not None and current in cpu_sec:
            cpu_samples[current] = cpu_sec[current]
        stack.extend(children.get(current, []))
    return total / (1024 * 1024)


# ---------------------------------------------------------------- containers (#2629)

# docker run options that take no value; every other long option takes one unless written --opt=value.
DOCKER_RUN_BOOL_LONG = frozenset({
    "--rm", "--detach", "--interactive", "--tty", "--privileged", "--init", "--read-only",
    "--publish-all", "--no-healthcheck", "--oom-kill-disable", "--disable-content-trust", "--quiet",
    "--help", "--sig-proxy", "--use-api-socket",
})
DOCKER_RUN_BOOL_SHORT = frozenset("ditPq")
STARTED_AT_RE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)$")
DOCKER_SIZE_RE = re.compile(r"^\s*([\d.]+)\s*([KMGTP]?i?B)\s*$")
DOCKER_SIZE_UNITS = {
    "B": 1, "KB": 1000, "MB": 1000 ** 2, "GB": 1000 ** 3, "TB": 1000 ** 4, "PB": 1000 ** 5,
    "KIB": 1024, "MIB": 1024 ** 2, "GIB": 1024 ** 3, "TIB": 1024 ** 4, "PIB": 1024 ** 5,
}


def cgroup_root() -> Path:
    return Path(os.environ.get(CGROUP_ENV) or CGROUP_DEFAULT)


def process_argv(pids: set[int]) -> dict[int, list[str]]:
    """argv of each pid: /proc/<pid>/cmdline on Linux, ps -o args= elsewhere (words split on spaces)."""
    found: dict[int, list[str]] = {}
    if Path("/proc/self/cmdline").exists():
        for pid in pids:
            try:
                raw = Path(f"/proc/{pid}/cmdline").read_bytes()
            except OSError:
                continue
            words = [part.decode("utf-8", errors="replace") for part in raw.split(b"\0")]
            while words and words[-1] == "":
                words.pop()
            if words:
                found[pid] = words
        return found
    if not pids:
        return found
    text = run_text(["ps", "-o", "pid=,args=", "-p", ",".join(str(pid) for pid in sorted(pids))])
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit():
            found[int(parts[0])] = parts[1:]
    return found


def _clean_dest(path: str) -> str:
    return path.rstrip("/") or "/"


def _mount_from_volume_flag(value: str) -> Optional[tuple[str, str, str]]:
    """('bind', host path, dest) or ('volume', name, dest) for one -v value; None for an anonymous volume."""
    parts = value.split(":")
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return None
    source, dest = parts[0], parts[1]
    if source.startswith("/"):
        return "bind", os.path.realpath(source), _clean_dest(dest)
    return "volume", source, _clean_dest(dest)


def _mount_from_mount_flag(value: str) -> Optional[tuple[str, str, str]]:
    fields: dict[str, str] = {}
    for item in value.split(","):
        name, _eq, text = item.partition("=")
        fields[name.strip().lower()] = text.strip()
    kind = fields.get("type", "volume")
    source = fields.get("source") or fields.get("src") or ""
    dest = fields.get("target") or fields.get("destination") or fields.get("dst") or ""
    if not source or not dest:
        return None
    if kind == "bind":
        return "bind", os.path.realpath(source), _clean_dest(dest)
    if kind == "volume":
        return "volume", source, _clean_dest(dest)
    return None


def docker_run_signature(argv: list[str]) -> Optional[tuple[Any, ...]]:
    """(image, bind mounts, named volumes) of a `docker run` client's argv; None when argv is not one."""
    if not argv or os.path.basename(argv[0]) != "docker":
        return None
    if argv[1:2] == ["run"]:
        args = argv[2:]
    elif argv[1:3] == ["container", "run"]:
        args = argv[3:]
    else:
        return None
    mounts: list[tuple[str, str, str]] = []
    image: Optional[str] = None
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            image = args[index + 1] if index + 1 < len(args) else None
            break
        if arg.startswith("--"):
            name, eq, value = arg.partition("=")
            if not eq and name not in DOCKER_RUN_BOOL_LONG:
                index += 1
                value = args[index] if index < len(args) else ""
            if name == "--volume":
                mounts.append(_mount_from_volume_flag(value))  # type: ignore[arg-type]
            elif name == "--mount":
                mounts.append(_mount_from_mount_flag(value))  # type: ignore[arg-type]
        elif arg.startswith("-") and len(arg) > 1:
            letters = arg[1:]
            for position, letter in enumerate(letters):
                if letter in DOCKER_RUN_BOOL_SHORT:
                    continue
                value = letters[position + 1:]
                if value.startswith("="):
                    value = value[1:]
                if not value:
                    index += 1
                    value = args[index] if index < len(args) else ""
                if letter == "v":
                    mounts.append(_mount_from_volume_flag(value))  # type: ignore[arg-type]
                break
        else:
            image = arg
            break
        index += 1
    if not image:
        return ("?", (), ())
    binds = tuple(sorted({(source, dest) for kind, source, dest in filter(None, mounts) if kind == "bind"}))
    volumes = tuple(sorted({(source, dest) for kind, source, dest in filter(None, mounts) if kind == "volume"}))
    return image, binds, volumes


def parse_started_at(text: Any) -> Optional[float]:
    """Epoch seconds of docker's RFC3339Nano State.StartedAt."""
    if not isinstance(text, str):
        return None
    match = STARTED_AT_RE.match(text.strip())
    if match is None:
        return None
    fraction = (match.group(2) or "0")[:6].ljust(6, "0")
    zone = "+00:00" if match.group(3) == "Z" else match.group(3)
    try:
        moment = datetime.fromisoformat(f"{match.group(1)}.{fraction}{zone}")
    except ValueError:
        return None
    if moment.year <= 1:
        return None
    return moment.timestamp()


def container_facts(inspected: dict[str, Any]) -> Optional[dict[str, Any]]:
    """Image, mounts and start time of one `docker inspect` object."""
    container_id = inspected.get("Id")
    if not isinstance(container_id, str) or not container_id:
        return None
    config = inspected.get("Config") if isinstance(inspected.get("Config"), dict) else {}
    state = inspected.get("State") if isinstance(inspected.get("State"), dict) else {}
    binds: set[tuple[str, str]] = set()
    volumes: set[tuple[str, str]] = set()
    for mount in inspected.get("Mounts") or []:
        if not isinstance(mount, dict):
            continue
        dest = _clean_dest(str(mount.get("Destination") or ""))
        if mount.get("Type") == "bind" and mount.get("Source"):
            binds.add((os.path.realpath(str(mount["Source"])), dest))
        elif mount.get("Type") == "volume" and mount.get("Name"):
            volumes.add((str(mount["Name"]), dest))
    return {
        "id": container_id,
        "image": config.get("Image"),
        "binds": tuple(sorted(binds)),
        "volumes": frozenset(volumes),
        "started": parse_started_at(state.get("StartedAt")),
    }


def container_matches(facts: dict[str, Any], signature: tuple[Any, ...], since: float) -> bool:
    image, binds, volumes = signature
    started = facts.get("started")
    return (
        image != "?"
        and facts.get("image") == image
        and facts.get("binds") == binds
        and set(volumes) <= facts.get("volumes", frozenset())
        and started is not None
        and started >= since - CONTAINER_START_SLACK_SECONDS
    )


def docker_running_ids() -> Optional[list[str]]:
    text = run_text(["docker", "ps", "-q", "--no-trunc"], timeout=DOCKER_TIMEOUT_SECONDS)
    if text is None:
        return None
    return [line.strip() for line in text.splitlines() if line.strip()]


def docker_inspect(ids: list[str]) -> dict[str, dict[str, Any]]:
    """Facts per container id; a container that went away in between is simply missing."""
    if not ids:
        return {}
    text = run_text(["docker", "inspect", "--type", "container", *ids], timeout=DOCKER_TIMEOUT_SECONDS)
    if text is None and len(ids) > 1:
        found: dict[str, dict[str, Any]] = {}
        for container_id in ids:
            found.update(docker_inspect([container_id]))
        return found
    try:
        parsed = json.loads(text or "[]")
    except ValueError:
        return {}
    found = {}
    for item in parsed if isinstance(parsed, list) else []:
        if isinstance(item, dict):
            facts = container_facts(item)
            if facts is not None:
                found[facts["id"]] = facts
    return found


def _read_int_file(path: Path) -> Optional[int]:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


def cgroup_reading(container_id: str) -> Optional[tuple[float, float]]:
    """(memory GB, cumulative CPU seconds) of a container from its cgroup v2 files, or None."""
    root = cgroup_root()
    for directory in (root / "system.slice" / f"docker-{container_id}.scope", root / "docker" / container_id):
        current = _read_int_file(directory / "memory.current")
        if current is None:
            continue
        try:
            stat_text = (directory / "cpu.stat").read_text(encoding="utf-8")
        except OSError:
            continue
        usage = re.search(r"^usage_usec (\d+)$", stat_text, re.M)
        if usage is None:
            continue
        inactive = 0
        with contextlib.suppress(OSError):
            found = re.search(
                r"^inactive_file (\d+)$", (directory / "memory.stat").read_text(encoding="utf-8"), re.M
            )
            if found is not None:
                inactive = int(found.group(1))
        mem = current - inactive if 0 < inactive < current else current
        return mem / GIB, int(usage.group(1)) / 1_000_000
    return None


def parse_docker_size(text: str) -> Optional[float]:
    match = DOCKER_SIZE_RE.match(text)
    if match is None:
        return None
    unit = DOCKER_SIZE_UNITS.get(match.group(2).upper())
    if unit is None:
        return None
    return float(match.group(1)) * unit


def docker_stats_reading(container_id: str) -> Optional[tuple[float, float]]:
    """(memory GB, cores right now) of a container from `docker stats --no-stream`, or None."""
    text = run_text(
        ["docker", "stats", "--no-stream", "--no-trunc", "--format", "{{json .}}", container_id],
        timeout=DOCKER_TIMEOUT_SECONDS,
    )
    if not text:
        return None
    try:
        row = json.loads(text.strip().splitlines()[0])
    except (ValueError, IndexError):
        return None
    if not isinstance(row, dict):
        return None
    mem_bytes = parse_docker_size(str(row.get("MemUsage", "")).split("/")[0])
    try:
        cores = float(str(row.get("CPUPerc", "")).strip().rstrip("%")) / 100
    except ValueError:
        return None
    if mem_bytes is None or not math.isfinite(cores):
        return None
    return mem_bytes / GIB, max(0.0, cores)


class ContainerMeter:
    """Finds the containers a check's `docker run` clients started and reads their memory and CPU.

    A container belongs to the check when its image and mounts are the ones a client in the
    check's tree asked for and it started after the check did. More such containers than clients,
    or a container that cannot be read, makes the whole run unmeasured: nothing is guessed.
    """

    def __init__(self, started_wall: float) -> None:
        self.started_wall = started_wall
        self.saw_client = False
        self.failed = False
        self.cpu: dict[str, float] = {}  # cumulative CPU seconds per counted container
        self.last_read: dict[str, float] = {}  # monotonic time of the last docker stats reading
        self.read_any = False
        self.facts: dict[str, Optional[dict[str, Any]]] = {}

    @property
    def measured(self) -> Optional[bool]:
        """None without a docker run client; True when every container was found and read."""
        if not self.saw_client:
            return None
        return self.read_any and not self.failed

    @property
    def cpu_total(self) -> float:
        return sum(self.cpu.values())

    def sample(self, tree_pids: set[int]) -> Optional[float]:
        """Memory GB of this check's containers now (None when there is no client or nothing to add)."""
        clients: dict[tuple[Any, ...], int] = defaultdict(int)
        for argv in process_argv(tree_pids).values():
            signature = docker_run_signature(argv)
            if signature is not None:
                clients[signature] += 1
        if not clients:
            return None
        self.saw_client = True
        if self.failed:
            return None
        ids = docker_running_ids()
        if ids is None:
            self.failed = True
            return None
        unknown = [container_id for container_id in ids if container_id not in self.facts]
        if unknown:
            found = docker_inspect(unknown)
            for container_id in unknown:
                self.facts[container_id] = found.get(container_id)
        ours: list[str] = []
        for signature, count in clients.items():
            matched = [
                container_id
                for container_id in ids
                if self.facts.get(container_id) is not None
                and container_matches(self.facts[container_id], signature, self.started_wall)  # type: ignore[arg-type]
            ]
            if len(matched) > count:
                self.failed = True
                return None
            ours.extend(matched)
        mem_total = 0.0
        now = time.monotonic()
        for container_id in ours:
            reading = cgroup_reading(container_id)
            if reading is not None:
                mem_gb, cpu_s = reading
                self.cpu[container_id] = max(self.cpu.get(container_id, 0.0), cpu_s)
            else:
                stats = docker_stats_reading(container_id)
                if stats is None:
                    still = docker_running_ids()
                    if still is not None and container_id not in still:
                        continue  # it ended between the listing and the reading
                    self.failed = True
                    return None
                mem_gb, cores = stats
                previous = self.last_read.get(container_id)
                if previous is not None:
                    self.cpu[container_id] = self.cpu.get(container_id, 0.0) + cores * max(0.0, now - previous)
                else:
                    self.cpu.setdefault(container_id, 0.0)
                self.last_read[container_id] = now
            mem_total += mem_gb
            self.read_any = True
        return mem_total


class Sampler(threading.Thread):
    """Samples the check's process tree every SAMPLE_SECONDS and keeps peak RSS and cumulative CPU.

    Containers the tree's `docker run` clients started are added (#2629) when they are measured.
    """

    def __init__(
        self,
        root: int,
        holder_path: Optional[Path],
        started: Optional[float] = None,
    ) -> None:
        super().__init__(daemon=True)
        self.root = root
        self.holder_path = holder_path
        self.started = time.monotonic() if started is None else started
        self.tree_peak = 0.0
        self.full_peak = 0.0
        self.containers = ContainerMeter(time.time())
        self.stop_event = threading.Event()
        self._lock = threading.Lock()
        self._active_cpu: dict[int, float] = {}
        self._completed_cpu = 0.0
        self._saw_cpu = False

    @property
    def container_measured(self) -> Optional[bool]:
        return self.containers.measured

    @property
    def peak(self) -> float:
        """Peak memory of the run: with its containers only when they were measured."""
        return self.full_peak if self.container_measured else self.tree_peak

    @property
    def cpu_tree(self) -> float:
        with self._lock:
            tree = self._completed_cpu + sum(self._active_cpu.values())
        return tree + self.containers.cpu_total if self.container_measured else tree

    def _record_cpu(self, cpu_snapshot: dict[int, float]) -> Optional[float]:
        with self._lock:
            if cpu_snapshot:
                self._saw_cpu = True
            for pid in list(self._active_cpu):
                if pid not in cpu_snapshot:
                    self._completed_cpu += self._active_cpu.pop(pid)
            for pid, cpu_s in cpu_snapshot.items():
                prev = self._active_cpu.get(pid)
                if prev is not None and cpu_s < prev:
                    self._completed_cpu += prev
                self._active_cpu[pid] = cpu_s
            if not self._saw_cpu:
                return None
            return self._completed_cpu + sum(self._active_cpu.values())

    def sample(self) -> None:
        cpu_snapshot: dict[int, float] = {}
        tree_pids: set[int] = set()
        rss = process_rss_gb(self.root, cpu_snapshot, tree_pids=tree_pids)
        if rss is None:
            return
        container_mem = self.containers.sample(tree_pids) if tree_pids else None
        measured = self.container_measured
        rss_now = rss + (container_mem or 0.0) if measured else rss
        self.tree_peak = max(self.tree_peak, rss)
        self.full_peak = max(self.full_peak, rss_now)
        cpu_total = self._record_cpu(cpu_snapshot)
        if measured:
            cpu_total = (cpu_total or 0.0) + self.containers.cpu_total
        if self.holder_path is None:
            return
        holder = read_json(self.holder_path, None)
        if isinstance(holder, dict):
            holder["rss_gb_now"] = round(rss_now, 4)
            if measured is False:
                # A container is running but not measured: keep the full reservation (no discount).
                holder.pop("rss_gb_peak", None)
            else:
                holder["rss_gb_peak"] = round(self.peak, 4)
            if cpu_total is not None:
                elapsed = max(0.0, time.monotonic() - self.started)
                if elapsed > 0:
                    holder["cores_now"] = round(cpu_total / elapsed, 2)
            try:
                write_json_atomic(self.holder_path, holder)
            except OSError:
                pass

    def run(self) -> None:
        self.sample()
        while not self.stop_event.wait(SAMPLE_SECONDS):
            self.sample()


def vm_nonreclaim_gb() -> Optional[float]:
    text = run_text(["vm_stat"])
    if text is None:
        return linux_nonreclaim_gb()
    page = re.search(r"page size of (\d+) bytes", text)
    if page is None:
        return None
    pages = 0
    for label in ("Anonymous pages", "Pages wired down", "Pages occupied by compressor"):
        found = re.search(rf"{label}:\s+(\d+)\.", text)
        if found is None:
            return None
        pages += int(found.group(1))
    return pages * int(page.group(1)) / GIB


def linux_nonreclaim_gb() -> Optional[float]:
    """Memory the kernel cannot reclaim on Linux: MemTotal - MemAvailable."""
    values = meminfo_kib()
    total, available = values.get("MemTotal"), values.get("MemAvailable")
    if total is None or available is None:
        return None
    return max(0, total - available) * KIB / GIB


def linux_swap_used_pct() -> Optional[float]:
    """(SwapTotal - SwapFree) / SwapTotal on Linux; None without swap, like total_mb <= 0 below."""
    values = meminfo_kib()
    total, free = values.get("SwapTotal"), values.get("SwapFree")
    if total is None or free is None or total <= 0:
        return None
    return round((total - free) / total * 100, 1)


def swap_used_pct() -> Optional[float]:
    text = run_text(["sysctl", "-n", "vm.swapusage"])
    if text is None:
        return linux_swap_used_pct()
    total = re.search(r"total = ([\d.]+)([MG])", text)
    used = re.search(r"used = ([\d.]+)([MG])", text)
    if total is None or used is None:
        return None
    scale = {"M": 1.0, "G": 1024.0}
    total_mb = float(total.group(1)) * scale[total.group(2)]
    used_mb = float(used.group(1)) * scale[used.group(2)]
    if total_mb <= 0:
        return None
    return round(used_mb / total_mb * 100, 1)


def machine_snapshot(other_holders: list[dict[str, Any]]) -> dict[str, Any]:
    checks = sum(float(holder.get("rss_gb_now") or 0) for holder in other_holders)
    nonreclaim = vm_nonreclaim_gb()
    return {
        "nonreclaim_gb": None if nonreclaim is None else round(nonreclaim, 3),
        "checks_rss_gb": round(checks, 3),
        "swap_used_pct": swap_used_pct(),
    }


def check_nice_step(parent_nice: int) -> int:
    """Nice steps a check adds to its caller's niceness: min(parent + 10, 19), so never more than 19."""
    return max(0, min(CHECK_NICE_STEP, CHECK_NICE_MAX - parent_nice))


def lower_check_priority() -> None:
    """preexec_fn for a check: runs in the child before exec, so only the check and its descendants are niced."""
    with contextlib.suppress(OSError):
        os.nice(check_nice_step(os.getpriority(os.PRIO_PROCESS, 0)))


def format_timeout_min(minutes: float) -> str:
    return str(int(minutes)) if minutes.is_integer() else f"{minutes:g}"


def resolve_timeout_min(options: argparse.Namespace) -> Optional[float]:
    """Runtime limit in minutes after admission; None means unlimited (0)."""
    minutes = getattr(options, "timeout_min", None)
    if minutes is None:
        raw = os.environ.get(TIMEOUT_ENV, "").strip()
        if not raw:
            minutes = DEFAULT_TIMEOUT_MIN
        else:
            try:
                minutes = float(raw)
            except ValueError:
                minutes = None
            if minutes is None or not math.isfinite(minutes) or minutes < 0:
                print(
                    f"checkq: invalid {TIMEOUT_ENV}={raw!r}, "
                    f"using default {format_timeout_min(DEFAULT_TIMEOUT_MIN)}m",
                    file=sys.stderr,
                )
                minutes = DEFAULT_TIMEOUT_MIN
    if minutes <= 0:
        return None
    return float(minutes)


def _group_alive(child: subprocess.Popen[Any], pgid: int) -> bool:
    """True while the direct child or any process in its process group still exists."""
    if child.poll() is None:
        return True
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def _signal_group(pgid: int, signum: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signum)


def stop_timed_out_group(
    child: subprocess.Popen[Any],
    pgid: int,
    grace_seconds: float = TIMEOUT_GRACE_SECONDS,
) -> None:
    """Send SIGTERM to the check's process group, wait up to grace_seconds, then SIGKILL survivors."""
    _signal_group(pgid, signal.SIGTERM)
    grace_deadline = time.monotonic() + grace_seconds
    while _group_alive(child, pgid) and time.monotonic() < grace_deadline:
        time.sleep(0.05)
    if _group_alive(child, pgid):
        _signal_group(pgid, signal.SIGKILL)
        kill_deadline = time.monotonic() + TIMEOUT_KILL_WAIT_SECONDS
        while _group_alive(child, pgid) and time.monotonic() < kill_deadline:
            time.sleep(0.05)


def run_command(
    command: list[str],
    holder_path: Optional[Path],
    timeout_min: Optional[float] = DEFAULT_TIMEOUT_MIN,
) -> tuple[int, float, float, float, float, bool, Optional[bool]]:
    """Run the command in its own process group.

    Returns (exit code, ran s, rusage cpu s, tree cpu s, peak RSS GB, timed_out, container_measured);
    container_measured is None when the check started no container.
    """
    environment = dict(os.environ)
    environment[HELD_ENV] = str(os.getpid())
    try:
        child = subprocess.Popen(
            command,
            env=environment,
            preexec_fn=lower_check_priority,
            start_new_session=True,
        )
    except OSError as error:
        print(f"checkq: cannot run {command[0]}: {error}", file=sys.stderr)
        return 127, 0.0, 0.0, 0.0, 0.0, False, None

    pgid = child.pid
    group_done = False

    def forward(signum: int, _frame: Any) -> None:
        if not group_done:
            _signal_group(pgid, signum)

    previous: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        previous = {
            sig: signal.signal(sig, forward)
            for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
        }
    started = time.monotonic()
    timeout_s = None if timeout_min is None or timeout_min <= 0 else timeout_min * 60.0
    sampler = Sampler(child.pid, holder_path, started=started)
    sampler.start()
    timed_out = False
    returncode = 0
    try:
        try:
            returncode = child.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            stop_timed_out_group(child, pgid)
    finally:
        group_done = True
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        sampler.stop_event.set()
        sampler.join(timeout=SAMPLE_SECONDS + 30)
    ran = time.monotonic() - started
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu = usage.ru_utime + usage.ru_stime
    cpu_tree = max(cpu, sampler.cpu_tree)
    code = TIMEOUT_EXIT if timed_out else (returncode if returncode >= 0 else 128 - returncode)
    return code, ran, cpu, cpu_tree, sampler.peak, timed_out, sampler.container_measured


def git_head(cwd: str) -> Optional[str]:
    text = run_text(["git", "-C", cwd, "rev-parse", "HEAD"])
    return text.strip() if text and text.strip() else None


def append_record(record: dict[str, Any]) -> None:
    try:
        ensure_dirs()
        with runs_path().open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as error:
        print(f"checkq: cannot record run: {error}", file=sys.stderr)


# ---------------------------------------------------------------- commands


def find_receipt(head: str, exit_code: int, since_days: int = RECEIPT_DAYS) -> Optional[dict[str, Any]]:
    """The latest queued run of this commit that exited with exit_code, within since_days."""
    wanted = head.lower()
    cutoff = datetime.now(timezone.utc) - timedelta(days=since_days)
    found: Optional[dict[str, Any]] = None
    found_started: Optional[datetime] = None
    for record in read_runs():
        if str(record.get("head") or "").lower() != wanted:
            continue
        if record.get("exit") != exit_code or record.get("queued") is not True:
            continue
        if record.get("timed_out") is True:
            continue
        try:
            started = datetime.fromisoformat(str(record.get("start")))
        except ValueError:
            continue
        if started.tzinfo is None:
            started = started.replace(tzinfo=timezone.utc)
        if started < cutoff:
            continue
        if found_started is None or started >= found_started:
            found = record
            found_started = started
    return found


def exec_direct(command: list[str]) -> int:
    try:
        os.execvp(command[0], command)
    except OSError as error:
        print(f"checkq: cannot run {command[0]}: {error}", file=sys.stderr)
        return 127
    return 127  # unreachable: execvp replaces this process


def command_run(options: argparse.Namespace) -> int:
    command = list(options.command)
    if command and command[0] == "--":
        command = command[1:]
    if not command:
        print("checkq: no command after --", file=sys.stderr)
        return 2
    if nested_under_holder():
        return exec_direct(command)

    cwd = os.getcwd()
    timeout_min = resolve_timeout_min(options)
    project = project_name(cwd, options.project)
    key = cmd_key(project, command, cwd)
    family = family_spec(project, command, cwd)
    waited_from = time.monotonic()
    budget_mem: Optional[float] = None
    budget_cores: Optional[float] = None
    table_budget: Optional[dict[str, Any]] = None
    unknown: Optional[str] = None
    try:
        table_budget = load_check_budget()
        budget_mem, budget_cores = resolve_budget(options, table_budget)
        ensure_dirs()
    except (Unknown, OSError) as error:
        unknown = str(error)
    if unknown is not None:
        print(f"checkq: unknown ({unknown}), running unqueued", file=sys.stderr)
        budget_mem = budget_cores = None
    est_mem, est_cores, est_source = estimate(
        key, options.mem_gb, options.cores, table_budget, read_runs(), family=family
    )

    gate: Optional[tuple[int, int]] = None
    other_holders: list[dict[str, Any]] = []
    admitted_mem_gb: Optional[float] = None
    admitted_cores: Optional[float] = None
    queue_ready = (
        unknown is None
        and budget_mem is not None
        and budget_cores is not None
        and est_mem is not None
        and est_cores is not None
    )
    if queue_ready:
        entry = {
            "pid": os.getpid(),
            "project": project,
            "priority": options.priority,
            "enqueued_at": time.time(),
            "last_seen": time.time(),
            "cmd": " ".join(command),
            "cwd": cwd,
            "mem_gb": est_mem,
            "cores": est_cores,
            "timeout_min": timeout_min,
        }
        try:
            fd, admitted_mem_gb, admitted_cores, other_holders = admit(
                entry, budget_mem, budget_cores, waited_from
            )
            gate = (os.getpid(), fd)
            print(
                f"checkq: admitted need={est_mem:.2f}GB/{est_cores:.2f} "
                f"after {int(time.monotonic() - waited_from)}s",
                file=sys.stderr,
            )
        except (Unknown, OSError) as error:
            print(f"checkq: unknown ({error}), running unqueued", file=sys.stderr)
    waited_s = round(time.monotonic() - waited_from, 1) if gate else 0.0

    start_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    snapshot = machine_snapshot(other_holders)
    holder_path = holders_dir() / f"{gate[0]}.json" if gate else None
    returncode, ran, cpu, cpu_tree, peak, timed_out, container_measured = run_command(
        command, holder_path, timeout_min=timeout_min
    )
    if gate is not None:
        release(gate[0], gate[1])
    if timed_out and timeout_min is not None:
        print(
            f"checkq: 运行超过 {format_timeout_min(timeout_min)} 分钟，已停止（名额已让出）",
            file=sys.stderr,
        )

    cores_mean = cpu / ran if ran > 0 else 0.0
    cores_tree_mean = cpu_tree / ran if ran > 0 else 0.0
    record = {
        "start": start_iso,
        "waited_s": waited_s,
        "ran_s": round(ran, 2),
        "exit": returncode,
        "timed_out": timed_out,
        "cmd": " ".join(command),
        "cmd_key": key,
        "cwd": cwd,
        "project": project,
        "head": git_head(cwd),
        "priority": options.priority,
        "queued": gate is not None,
        "est_mem_gb": est_mem,
        "est_cores": est_cores,
        "est_source": est_source,
        "mem_peak_gb": round(peak, 4),
        "cores_mean": round(cores_mean, 3),
        "cpu_s": round(cpu, 2),
        "cores_tree_mean": round(cores_tree_mean, 3),
        "cpu_tree_s": round(cpu_tree, 2),
        "budget_mem_gb": None if budget_mem is None else round(budget_mem, 3),
        "budget_cores": None if budget_cores is None else round(budget_cores, 3),
        "admitted_mem_gb": None if admitted_mem_gb is None else round(admitted_mem_gb, 3),
        "admitted_cores": None if admitted_cores is None else round(admitted_cores, 3),
        "nonreclaim_gb": snapshot["nonreclaim_gb"],
        "checks_rss_gb": snapshot["checks_rss_gb"],
        "swap_used_pct": snapshot["swap_used_pct"],
    }
    if container_measured is not None:
        record["container_measured"] = container_measured
    append_record(record)
    return returncode


# ---------------------------------------------------------------- read-only views

# status and report only read. Nothing below creates, writes, or locks a file that
# does not already exist, and nothing signals a process.


def fmt(value: float) -> str:
    return f"{round(value, 2):g}"


def fmt_text(value: Optional[float]) -> str:
    return "?" if value is None else fmt(float(value))


def fmt_opt(value: Optional[float], digits: int = 2) -> str:
    return "-" if value is None else f"{value:.{digits}f}"


def fmt_any(value: Any, digits: int = 2) -> str:
    return fmt_opt(float(value), digits) if is_number(value) else "-"


def numbers(records: list[dict[str, Any]], key: str) -> list[float]:
    return [float(record[key]) for record in records if is_number(record.get(key))]


def percentile(values: list[float], pct: float) -> Optional[float]:
    """Linear interpolation between sorted values, so the 50th percentile is the median."""
    if not values:
        return None
    ordered = sorted(values)
    position = (len(ordered) - 1) * pct / 100
    low = math.floor(position)
    high = math.ceil(position)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


def budget_source() -> str:
    env_mem, env_cores = parse_budget_env(os.environ.get(BUDGET_ENV))
    if env_mem is not None or env_cores is not None:
        return "env"
    try:
        local = roles.load_local_table(roles.get_local_table_path())
    except roles.TableError:
        local = None
    return "local" if isinstance(local, dict) and "check_budget" in local else "default"


def budget_summary() -> tuple[str, Optional[float], Optional[float]]:
    """The first status line, and the machine budget (memory GB, cores) when it is known."""
    source = budget_source()
    try:
        table_budget = load_check_budget()
    except Unknown as error:
        return f"budget=unknown ({error}) source={source}", None, None
    if table_budget is None:
        return f"budget=null source={source}", None, None
    try:
        memsize, ncpu = sysctl_values()
    except Unknown:
        memsize, ncpu = None, None
    try:
        mem, cores = resolve_budget(NO_FLAGS, table_budget)
    except Unknown as error:
        return f"budget=unknown ({error}) source={source}", None, None
    memsize_gb = None if memsize is None else memsize / GIB
    cache_gb = (
        None
        if memsize_gb is None
        else memsize_gb * table_budget["reserve_cache_pct"] / 100
    )
    line = (
        f"budget mem={fmt_text(mem)}GB cores={fmt_text(cores)} source={source} "
        f"memsize={fmt_text(memsize_gb)} ncpu={'?' if ncpu is None else ncpu} "
        f"reserve={fmt_text(table_budget['reserve_system_gb'])}"
        f"+{fmt_text(table_budget['reserve_sessions_gb'])}"
        f"+{fmt_text(cache_gb)}GB/{fmt_text(table_budget['reserve_cores'])}"
    )
    return line, mem, cores


def holder_files() -> list[Path]:
    try:
        names = os.listdir(holders_dir())
    except FileNotFoundError:
        return []
    return [holders_dir() / name for name in sorted(names) if name.endswith(".json")]


def probe_held(path: Path) -> bool:
    """True while another process holds the flock on path. Never creates the file."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        return False
    except OSError as error:
        raise Unknown(f"cannot open {path.name}: {error}") from error
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


@contextlib.contextmanager
def read_locked(path: Path, timeout: float) -> Iterator[None]:
    """Shared lock for reading. A missing lock file means nothing is queued; it is not created."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except FileNotFoundError:
        yield
        return
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Unknown(f"{path.name} busy for {timeout:g}s")
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def status_snapshot() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Live holders and waiters, read under a shared queue lock. A dead holder is skipped, not removed."""
    now = time.time()
    with read_locked(queue_lock_path(), LOCK_WAIT_SECONDS):
        holders: list[dict[str, Any]] = []
        for path in holder_files():
            if not probe_held(path.with_suffix(".lock")):
                continue
            data = read_json(path, None)
            if isinstance(data, dict) and is_number(data.get("pid")):
                holders.append(data)
        waiters = [
            item
            for item in read_queue()
            if pid_alive(int(item["pid"]))
            and now - float(item.get("last_seen", 0.0)) <= WAITER_STALE_SECONDS
        ]
    return holders, waiters


def print_queue(
    holders: list[dict[str, Any]],
    waiters: list[dict[str, Any]],
    budget_mem: Optional[float],
    budget_cores: Optional[float],
    now: Optional[datetime] = None,
) -> None:
    if now is None:
        now = datetime.now(timezone.utc)
    now_ts = now.timestamp()
    ranked = sorted(waiters, key=lambda item: rank_key(item, holders, now_ts))
    admitted_mem = sum(float(holder.get("mem_gb") or 0) for holder in holders)
    counted_mem = total_counted_mem_gb(holders, now=now)
    admitted_cores = sum(counted_cores(holder.get("cores") or 0) for holder in holders)
    rss = sum(float(holder.get("rss_gb_now") or 0) for holder in holders)
    print(
        f"running={len(holders)} mem={fmt(admitted_mem)}/{fmt_text(budget_mem)}GB "
        f"counted={fmt(counted_mem)}GB "
        f"cores={fmt(admitted_cores)}/{fmt_text(budget_cores)} "
        f"now={fmt(rss)}GB waiting={len(ranked)}"
    )
    started = sorted(
        holders,
        key=lambda holder: parse_time(holder.get("since")) or datetime.min.replace(tzinfo=timezone.utc),
    )
    for holder in started:
        now_text = f"{fmt(float(holder.get('rss_gb_now') or 0))}GB"
        if is_number(holder.get("cores_now")):
            now_text += f"/{fmt(float(holder['cores_now']))}"
        elapsed_min = minutes_since(holder.get("since"), now)
        limit_min = holder.get("timeout_min")
        for_text = (
            f"{elapsed_min}m/{format_timeout_min(float(limit_min))}m"
            if is_number(limit_min) and float(limit_min) > 0
            else f"{elapsed_min}m"
        )
        line = (
            f"pid={int(holder['pid'])} project={holder.get('project')} "
            f"priority={holder.get('priority')} "
            f"need={fmt(float(holder.get('mem_gb') or 0))}GB/{fmt(float(holder.get('cores') or 0))} "
            f"now={now_text} "
            f"for={for_text} "
            f"cmd={str(holder.get('cmd') or '')[:STATUS_CMD_CHARS]}"
        )
        if is_low_use(holder, now):
            line += " low-use"
        print(line)
    for rank, item in enumerate(ranked, start=1):
        waited = max(0.0, time.time() - float(item.get("enqueued_at", time.time())))
        print(
            f"{rank} project={item.get('project')} priority={item.get('priority')} "
            f"need={fmt(float(item.get('mem_gb') or 0))}GB/{fmt(float(item.get('cores') or 0))} "
            f"waited={int(waited // 60)}m cmd={str(item.get('cmd') or '')[:STATUS_CMD_CHARS]}"
        )


def process_rows() -> list[tuple[int, int, str]]:
    text = run_text(["ps", "-A", "-o", "pid=,ppid=,command="], timeout=20.0)
    if text is None:
        raise Unknown("ps cannot list processes")
    rows: list[tuple[int, int, str]] = []
    for line in text.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            rows.append((int(parts[0]), int(parts[1]), parts[2]))
    return rows


def has_marked_ancestor(pid: int, parents: dict[int, int], marked: set[int]) -> bool:
    current = parents.get(pid)
    for _hop in range(64):
        if current is None or current <= 1:
            return False
        if current in marked:
            return True
        current = parents.get(current)
    return False


def process_cwds(pids: list[int]) -> dict[int, str]:
    try:
        done = subprocess.run(
            ["lsof", "-a", "-d", "cwd", "-F", "pn", "-p", ",".join(str(pid) for pid in pids)],
            capture_output=True,
            text=True,
            timeout=20.0,
        )
    except (OSError, subprocess.SubprocessError):
        return {}
    if done.returncode not in (0, 1):  # lsof exits 1 when some pid has already gone
        return {}
    cwds: dict[int, str] = {}
    current: Optional[int] = None
    for line in done.stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            current = int(line[1:])
        elif line.startswith("n") and current is not None:
            cwds.setdefault(current, line[1:])
    return cwds


def worker_for(cwd: Optional[str], agents: list[dict[str, Any]]) -> str:
    """The worker whose herdr cwd is the longest path prefix of cwd."""
    if not cwd:
        return "-"
    best = "-"
    best_length = -1
    for agent in agents:
        name = agent.get("name")
        root = agent.get("cwd")
        if not isinstance(name, str) or not name or not isinstance(root, str) or not root:
            continue
        root = root.rstrip("/")
        if (cwd == root or cwd.startswith(root + "/")) and len(root) > best_length:
            best, best_length = name, len(root)
    return best


def print_unqueued(holder_pids: Optional[set[int]]) -> None:
    if holder_pids is None:
        print("unqueued: unknown (queue state unreadable)")
        return
    try:
        rows = process_rows()
    except Unknown as error:
        print(f"unqueued: unknown ({error})")
        return
    heavy = {
        pid: (ppid, command)
        for pid, ppid, command in rows
        if any(pattern in command for pattern in HEAVY_PATTERNS)
    }
    parents = {pid: ppid for pid, ppid, _command in rows}
    # A holder is `checkq.py run -- <heavy command>`, and a shell that launched it
    # (`zsh -c '... checkq.py run -- ...'`) names the same command: both are queued.
    queued = set(holder_pids)
    for holder in holder_pids:
        current = parents.get(holder)
        for _hop in range(64):
            if current is None or current <= 1:
                break
            queued.add(current)
            current = parents.get(current)
    marked = holder_pids | (set(heavy) - queued)
    top = [
        pid
        for pid in sorted(heavy)
        if pid not in queued and not has_marked_ancestor(pid, parents, marked)
    ]
    if not top:
        print("unqueued: none")
        return
    cwds = process_cwds(top)
    agents = capacity.read_agents() or []
    for pid in top:
        cwd = cwds.get(pid)
        print(
            f"unqueued: {worker_for(cwd, agents)} pid={pid} cwd={cwd or '-'} "
            f"cmd={heavy[pid][1][:STATUS_CMD_CHARS]}"
        )


def command_status(options: argparse.Namespace) -> int:
    budget_line, budget_mem, budget_cores = budget_summary()
    print(budget_line)
    try:
        holders, waiters = status_snapshot()
    except (Unknown, OSError):
        print("running=unknown")
        holder_pids: Optional[set[int]] = None
    else:
        print_queue(holders, waiters, budget_mem, budget_cores)
        holder_pids = {int(holder["pid"]) for holder in holders}
    if options.scan:
        print_unqueued(holder_pids)
    return 0


def window_records(hours: float) -> list[dict[str, Any]]:
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    kept: list[dict[str, Any]] = []
    for record in read_runs():
        started = parse_time(record.get("start"))
        if started is not None and started >= cutoff:
            kept.append(record)
    return kept


def band_of(record: dict[str, Any]) -> Optional[str]:
    """Which band of the budget a queued run was admitted into: admitted cores over budget cores."""
    admitted = record.get("admitted_cores")
    budget = record.get("budget_cores")
    if record.get("queued") is not True or not is_number(admitted) or not is_number(budget):
        return None
    if float(budget) <= 0:
        return None
    ratio = float(admitted) / float(budget)
    if ratio < 0.5:
        return "lt50"
    if ratio < 0.8:
        return "50-80"
    return "ge80"


def memory_suggestion(table_budget: dict[str, Any], noncheck_p95: Optional[float], swap_max: Optional[float]) -> Optional[str]:
    system = float(table_budget["reserve_system_gb"])
    sessions = float(table_budget["reserve_sessions_gb"])
    up: Optional[int] = None
    down: Optional[int] = None
    if noncheck_p95 is not None:
        if noncheck_p95 > system + sessions:
            up = math.ceil(noncheck_p95 - sessions)
        elif (
            swap_max is not None
            and swap_max <= SWAP_CALIBRATION_LIMIT
            and (system + sessions) - noncheck_p95 >= MEMORY_DOWN_MARGIN_GB
        ):
            difference = (system + sessions) - noncheck_p95
            down = max(0, math.floor(system - difference / 2))
    swap: Optional[int] = None
    if swap_max is not None and swap_max > SWAP_UP_LIMIT:
        swap = math.ceil(system + SWAP_STEP_GB)
    if up is not None and (swap is None or up >= swap):
        return f"suggest: reserve_system_gb={up} (memory-up: p95={noncheck_p95:.2f}GB)"
    if swap is not None:
        return f"suggest: reserve_system_gb={swap} (swap: swap_max_pct={swap_max:.1f})"
    if down is not None:
        return f"suggest: reserve_system_gb={down} (memory-down: p95={noncheck_p95:.2f}GB)"
    return None


def cores_suggestion(
    bands: dict[str, dict[str, list[dict[str, Any]]]],
    table_budget: dict[str, Any],
    ncpu: int,
    wait_p90: Optional[float],
) -> Optional[str]:
    ratios: list[float] = []
    for groups in bands.values():
        if len(groups["lt50"]) < CORE_BAND_MIN or len(groups["ge80"]) < CORE_BAND_MIN:
            continue
        low = percentile(numbers(groups["lt50"], "ran_s"), 50)
        high = percentile(numbers(groups["ge80"], "ran_s"), 50)
        if low and high is not None:
            ratios.append(high / low)
    if not ratios:
        return None
    ratio = statistics.median(ratios)
    reserve = int(table_budget["reserve_cores"])
    if ratio > CORES_UP_RATIO:
        budget_cores = ncpu - reserve
        if budget_cores <= 0:
            return None
        new_reserve = max(0, ncpu - math.floor(budget_cores / ratio))
        if new_reserve != reserve:
            return f"suggest: reserve_cores={new_reserve} (cores: r={ratio:.2f})"
        return None
    if ratio < CORES_DOWN_RATIO and wait_p90 is not None and wait_p90 >= WAIT_P90_CORES_SECONDS and reserve >= 1:
        return f"suggest: reserve_cores={reserve - 1} (cores: r={ratio:.2f})"
    return None


def unseen_suggestion(records: list[dict[str, Any]], table_budget: dict[str, Any]) -> Optional[str]:
    unseen = float(table_budget["unseen_mem_gb"])
    peaks = [
        float(record["mem_peak_gb"])
        for record in records
        if record.get("est_source") == "default"
        and is_number(record.get("mem_peak_gb"))
        and float(record["mem_peak_gb"]) > unseen
    ]
    if len(peaks) < 3:
        return None
    top = max(peaks)
    return f"suggest: unseen_mem_gb={math.ceil(top)} (unseen: n={len(peaks)} peak_max={top:.2f})"


def suggestions(
    records: list[dict[str, Any]],
    bands: dict[str, dict[str, list[dict[str, Any]]]],
    noncheck_p95: Optional[float],
    swap_max: Optional[float],
    wait_p90: Optional[float],
) -> list[str]:
    try:
        table_budget = load_check_budget()
        _memsize, ncpu = sysctl_values()
    except Unknown:
        return ["suggest: none"]
    if table_budget is None:
        return ["suggest: none"]
    lines = [
        line
        for line in (
            memory_suggestion(table_budget, noncheck_p95, swap_max),
            cores_suggestion(bands, table_budget, ncpu, wait_p90),
            unseen_suggestion(records, table_budget),
        )
        if line
    ]
    return lines or ["suggest: none"]


def command_report(options: argparse.Namespace) -> int:
    records = window_records(options.hours)
    if not records:
        print(f"no runs in the last {options.hours:g}h")
    by_project: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in records:
        by_project[str(record.get("project") or "unknown")].append(record)
        by_key[str(record.get("cmd_key") or "")].append(record)
    for project in sorted(by_project):
        group = by_project[project]
        waits = numbers(group, "waited_s")
        runs = numbers(group, "ran_s")
        peaks = numbers(group, "mem_peak_gb")
        unqueued = sum(1 for record in group if record.get("queued") is not True)
        timed_out = sum(1 for record in group if record.get("timed_out") is True)
        print(
            f"project={project} runs={len(group)} "
            f"wait_p50={fmt_opt(percentile(waits, 50), 1)} wait_p90={fmt_opt(percentile(waits, 90), 1)} "
            f"run_p50={fmt_opt(percentile(runs, 50), 1)} run_p90={fmt_opt(percentile(runs, 90), 1)} "
            f"mem_peak_p90={fmt_opt(percentile(peaks, 90))} unqueued={unqueued} "
            f"timed_out={timed_out}"
        )
    bands: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for key in sorted(by_key):
        group = by_key[key]
        if not key or len(group) < MIN_BAND_RUNS:
            continue
        peaks = numbers(group, "mem_peak_gb")
        cores = numbers(group, "cores_mean")
        tree_cores = numbers(group, "cores_tree_mean")
        over = sum(
            1
            for record in group
            if is_number(record.get("est_mem_gb"))
            and is_number(record.get("mem_peak_gb"))
            and float(record["mem_peak_gb"]) > OVER_ESTIMATE * float(record["est_mem_gb"])
        )
        latest = group[-1]
        print(
            f"cmd={key[:REPORT_CMD_CHARS]} runs={len(group)} "
            f"est={fmt_any(latest.get('est_mem_gb'))}GB/{fmt_any(latest.get('est_cores'))} "
            f"peak_max={fmt_opt(max(peaks) if peaks else None)} "
            f"cores_mean={fmt_opt(sum(cores) / len(cores) if cores else None)} "
            f"cores_tree={fmt_opt(sum(tree_cores) / len(tree_cores) if tree_cores else None)} "
            f"over_est={over}"
        )
        groups: dict[str, list[dict[str, Any]]] = {band: [] for band in BANDS}
        for record in group:
            band = band_of(record)
            if band is not None:
                groups[band].append(record)
        bands[key] = groups
        for band in BANDS:
            members = groups[band]
            print(
                f"cmd={key[:REPORT_CMD_CHARS]} band={band} runs={len(members)} "
                f"run_p50={fmt_opt(percentile(numbers(members, 'ran_s'), 50), 1)}"
            )
    source_counts = Counter(str(record.get("est_source") or "") for record in records)
    waited_gt60 = sum(
        1
        for record in records
        if is_number(record.get("waited_s")) and float(record["waited_s"]) > WAIT_LOG_SECONDS
    )
    family_under = sum(
        1
        for record in records
        if record.get("est_source") == FAMILY_SOURCE
        and is_number(record.get("est_mem_gb"))
        and is_number(record.get("mem_peak_gb"))
        and float(record["mem_peak_gb"]) > MEASURED_MULTIPLIER * float(record["est_mem_gb"])
    )
    known_sources = ("default", FAMILY_SOURCE, "history", "flag")
    source_parts = [f"{name}={source_counts[name]}" for name in known_sources]
    for name in sorted(source_counts):
        if name and name not in known_sources:
            source_parts.append(f"{name}={source_counts[name]}")
    print(
        f"est_source {' '.join(source_parts)} "
        f"waited_gt60={waited_gt60} family_under={family_under}"
    )
    noncheck = [
        float(record["nonreclaim_gb"]) - float(record["checks_rss_gb"])
        for record in records
        if is_number(record.get("nonreclaim_gb")) and is_number(record.get("checks_rss_gb"))
    ]
    noncheck_p95 = percentile(noncheck, 95)
    swaps = numbers(records, "swap_used_pct")
    swap_max = max(swaps) if swaps else None
    wait_p90 = percentile(numbers(records, "waited_s"), 90)
    print(
        f"noncheck_gb p50={fmt_opt(percentile(noncheck, 50))} p95={fmt_opt(noncheck_p95)} "
        f"max={fmt_opt(max(noncheck) if noncheck else None)} "
        f"swap_max_pct={fmt_opt(swap_max, 1)} wait_p90={fmt_opt(wait_p90, 1)}"
    )
    for line in suggestions(records, bands, noncheck_p95, swap_max, wait_p90):
        print(line)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="checkq.py", description=__doc__.split("\n")[0])
    actions = parser.add_subparsers(dest="action", required=True)
    run = actions.add_parser("run", help="run one check through the queue")
    run.add_argument("--project")
    run.add_argument("--priority", choices=("work", "merge"), default="work")
    run.add_argument("--mem-gb", type=float)
    run.add_argument("--cores", type=float)
    run.add_argument("--budget-mem-gb", type=float)
    run.add_argument("--budget-cores", type=float)
    run.add_argument(
        "--timeout-min",
        type=float,
        help="runtime limit in minutes after admission (default 45, 0 for no limit)",
    )
    run.add_argument("command", nargs=argparse.REMAINDER)
    status = actions.add_parser("status", help="print budget, admitted checks and queue (read only)")
    status.add_argument("--scan", action="store_true", help="also list heavy processes outside the queue")
    report = actions.add_parser("report", help="summarize recent runs and suggest reserve changes (read only)")
    report.add_argument("--hours", type=float, default=24.0)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    options = build_parser().parse_args(argv)
    if options.action == "run":
        if options.timeout_min is not None and (
            not math.isfinite(options.timeout_min) or options.timeout_min < 0
        ):
            print("checkq: --timeout-min must be non-negative", file=sys.stderr)
            return 2
        return command_run(options)
    if options.action == "status":
        return command_status(options)
    if options.hours <= 0:
        print("checkq: --hours must be positive", file=sys.stderr)
        return 2
    return command_report(options)


if __name__ == "__main__":
    sys.exit(main())
