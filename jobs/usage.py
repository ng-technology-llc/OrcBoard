"""Background collector for cswap and agy-swap account usage (#2284)."""

import json
import logging
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import threading
import time

import common.beats
import domain.usage
import readonly
import redaction
import store.state

LOG = logging.getLogger("server")

# Cadence and timeout constants (sources documented in issue #2284):
# - cswap: claude_swap/poll_policy.py limits upstream polling via SERVE_TTL_S=180 and nextPollAt;
#   reading `cswap list --json` every 60s returns cached data without triggering extra 429s.
# - agy-swap: list/refresh take exclusive state lock (`cli.py:158-166`); `list --cached --json` takes ~0.05s;
#   `auto.py:23` refreshes idle accounts every ~10m; worst-case single `refresh` takes ~100s+
#   (2 hosts * 15s + 60s `agy models` token renewal + re-read).
READ_INTERVAL_SECONDS = 60.0
CSWAP_TIMEOUT_SECONDS = 60
AGY_READ_TIMEOUT_SECONDS = 30
AGY_REFRESH_INTERVAL_SECONDS = 600.0
AGY_REFRESH_AGE_SECONDS = 600.0
AGY_MANUAL_AGE_SECONDS = 60.0
AGY_REFRESH_TIMEOUT_SECONDS = 150
AGY_REFRESH_BUDGET_SECONDS = 240.0
MANUAL_COOLDOWN_SECONDS = 60.0
VERSION_TIMEOUT_SECONDS = 10

_TOOL_ORDER = ("claude", "agy")
_TOOL_META = {
    "claude": {"name": "Claude", "cmd": "cswap", "env": "ORCBOARD_CSWAP"},
    "agy": {"name": "agy", "cmd": "agy-swap", "env": "ORCBOARD_AGY_SWAP"},
}


def _kill_process_group(pgid: int) -> None:
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except OSError:
        try:
            os.kill(pgid, signal.SIGKILL)
        except OSError:
            pass


def run_command(argv, timeout):
    """Run argv in a new session, capturing stdout/stderr, and kill its process group on timeout."""
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_group(proc.pid)
        if proc.stdout is not None:
            proc.stdout.close()
        if proc.stderr is not None:
            proc.stderr.close()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
        raise
    return subprocess.CompletedProcess(argv, proc.returncode, stdout=stdout, stderr=stderr)


def _detect_instance_kind() -> str:
    """Determine once at collector construction: readonly, copy, or live (same rule as readonly.py:256-264)."""
    if readonly.ENABLED:
        return "readonly"
    state_val = store.state.STATE_PATH
    if not state_val:
        return "copy"
    live_dir = Path("~/.local/state/orcboard").expanduser().resolve()
    try:
        state_path = Path(state_val).expanduser().resolve()
        state_path.relative_to(live_dir)
        return "live"
    except ValueError:
        return "copy"


def _find_command(name: str, env_var: str) -> str | None:
    """Locate command path: env override (empty string means absent), then PATH, then ~/.local/bin."""
    if env_var in os.environ:
        raw = os.environ[env_var].strip()
        if not raw:
            return None
        candidate = Path(raw).expanduser()
        return str(candidate) if candidate.is_file() and os.access(candidate, os.X_OK) else None

    found = shutil.which(name)
    if found:
        return found

    local_bin = Path("~/.local/bin").expanduser() / name
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    return None


def _sanitize_error(text: str) -> str:
    return redaction.redact(text).replace("@", "[已隐去]")


def _due_agy_numbers(raw_accounts: list[dict], age_threshold: float) -> list[int]:
    """Select enabled, non-quarantined accounts whose usageAgeSeconds >= threshold or missing, stalest first."""
    candidates: list[tuple[int, float, int]] = []
    for acc in raw_accounts:
        if not isinstance(acc, dict):
            continue
        num = acc.get("number")
        if isinstance(num, bool) or not isinstance(num, int):
            continue
        if acc.get("disabled") is True or acc.get("quarantined") is True:
            continue
        age = acc.get("usageAgeSeconds")
        if age is None or isinstance(age, bool) or not isinstance(age, (int, float)) or not math.isfinite(age):
            candidates.append((0, 0.0, num))
        elif age >= age_threshold:
            candidates.append((1, -float(age), num))
    candidates.sort()
    return [num for _, _, num in candidates]


class UsageCollector(threading.Thread):
    """Collects cswap and agy-swap usage snapshots without ever acquiring poller.lock."""

    def __init__(self, runner=None, clock=None):
        super().__init__(daemon=True, name="usage")
        self._runner = runner or run_command
        self._clock = clock or time.time
        self._kind = _detect_instance_kind()
        self._lock = threading.Lock()
        self._run_lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()

        start_now = float(self._clock())
        self._next_read_at: float | None = None
        self._next_agy_refresh_at: float = start_now + AGY_REFRESH_INTERVAL_SECONDS
        self._checked_at: float | None = None
        self._refreshing: bool = False
        self._manual_pending: bool = False
        self._in_pass: bool = False
        self._refresh_ready_at: float | None = None

        self._version_cache: dict[str, tuple[tuple[str, int | None], str | None]] = {}
        self._raw_agy_accounts: list[dict] = []
        self._tools: dict[str, dict] = {
            tid: {
                "present": False,
                "version": None,
                "read_at": None,
                "error": None,
                "accounts": [],
            }
            for tid in _TOOL_ORDER
        }

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()

    def run(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self.tick()
            except Exception:
                LOG.exception("用量采集轮次出错")
            self._wake.wait(timeout=1.0)

    def refresh(self) -> bool:
        """Schedule a manual refresh without running commands on the caller's thread."""
        if self._kind == "readonly":
            return False
        now = float(self._clock())
        with self._lock:
            if self._refreshing or self._in_pass:
                return False
            if self._refresh_ready_at is not None and now < self._refresh_ready_at:
                return False
            self._refreshing = True
            self._manual_pending = True
            self._refresh_ready_at = now + MANUAL_COOLDOWN_SECONDS
        self._wake.set()
        return True

    def snapshot(self) -> dict:
        """Return the current /api/usage JSON payload."""
        with self._lock:
            tools = []
            for tid in _TOOL_ORDER:
                st = self._tools[tid]
                if not st["present"]:
                    continue
                tools.append({
                    "id": tid,
                    "name": _TOOL_META[tid]["name"],
                    "version": st["version"],
                    "read_at": st["read_at"],
                    "error": st["error"],
                    "accounts": [
                        {**acc, "windows": [dict(w) for w in acc["windows"]]}
                        for acc in st["accounts"]
                    ],
                })
            return {
                "tools": tools,
                "checked_at": self._checked_at,
                "refreshing": self._refreshing or self._in_pass,
                "refresh_ready_at": self._refresh_ready_at,
            }

    def _get_version(self, tool_id: str, cmd_path: str) -> str | None:
        try:
            mtime_ns = os.stat(cmd_path).st_mtime_ns
        except OSError:
            mtime_ns = None
        cache_key = (cmd_path, mtime_ns)
        cached = self._version_cache.get(tool_id)
        if cached is not None and cached[0] == cache_key:
            return cached[1]
        version = None
        try:
            res = self._runner([cmd_path, "--version"], VERSION_TIMEOUT_SECONDS)
            if res.returncode == 0 and res.stdout:
                tokens = res.stdout.strip().split()
                if tokens:
                    version = _sanitize_error(tokens[-1])
        except (subprocess.TimeoutExpired, OSError):
            return None
        self._version_cache[tool_id] = (cache_key, version)
        return version

    def _read_tool(self, tool_id: str, cmd_path: str) -> list[dict] | None:
        meta = _TOOL_META[tool_id]
        cmd_name = meta["cmd"]
        version = self._get_version(tool_id, cmd_path)
        argv = [cmd_path, "list", "--json"] if tool_id == "claude" else [cmd_path, "list", "--cached", "--json"]
        timeout = CSWAP_TIMEOUT_SECONDS if tool_id == "claude" else AGY_READ_TIMEOUT_SECONDS

        read_now = float(self._clock())
        raw_accounts_out: list[dict] | None = None
        accounts: list[dict] | None = None
        error_msg: str | None = None

        try:
            res = self._runner(argv, timeout)
            stdout = res.stdout or ""
            if res.returncode != 0:
                parsed = None
                try:
                    parsed = json.loads(stdout)
                except ValueError:
                    parsed = None
                if isinstance(parsed, dict) and parsed.get("error") is not None:
                    _, error_msg = domain.usage.project(tool_id, parsed, read_now)
                else:
                    error_msg = f"{cmd_name} 运行失败（退出码 {res.returncode}）"
            else:
                try:
                    parsed = json.loads(stdout)
                except ValueError:
                    error_msg = f"{cmd_name} 输出无法解析"
                else:
                    projected, err = domain.usage.project(tool_id, parsed, read_now)
                    if err is not None:
                        error_msg = err
                    else:
                        accounts = projected
                        if isinstance(parsed, dict) and isinstance(parsed.get("accounts"), list):
                            raw_accounts_out = parsed["accounts"]
        except subprocess.TimeoutExpired:
            error_msg = f"{cmd_name} 运行超时（{timeout} 秒）"
        except OSError as exc:
            error_msg = f"{cmd_name} 无法运行：{_sanitize_error(str(exc))[:80]}"

        if error_msg is not None:
            error_msg = _sanitize_error(error_msg)

        with self._lock:
            st = self._tools[tool_id]
            st["present"] = True
            if version is not None:
                st["version"] = version
            if error_msg is None and accounts is not None:
                st["accounts"] = accounts
                st["read_at"] = read_now
                st["error"] = None
            else:
                st["error"] = error_msg
        return raw_accounts_out

    def _mark_absent(self, tool_id: str) -> None:
        with self._lock:
            self._tools[tool_id]["present"] = False

    def _run_agy_refresh(self, agy_cmd: str, is_manual: bool) -> None:
        pass_start = float(self._clock())
        self._next_agy_refresh_at = pass_start + AGY_REFRESH_INTERVAL_SECONDS
        threshold = AGY_MANUAL_AGE_SECONDS if is_manual else AGY_REFRESH_AGE_SECONDS
        due_numbers = _due_agy_numbers(self._raw_agy_accounts, threshold)
        if not due_numbers:
            return
        refreshed_any = False
        for num in due_numbers:
            if float(self._clock()) - pass_start >= AGY_REFRESH_BUDGET_SECONDS:
                break
            common.beats.step("usage", "agy-refresh")
            try:
                # Discard stdout/stderr completely: `agy-swap refresh` prints account emails.
                self._runner([agy_cmd, "refresh", str(num)], AGY_REFRESH_TIMEOUT_SECONDS)
            except (subprocess.TimeoutExpired, OSError):
                pass
            refreshed_any = True
        if refreshed_any:
            common.beats.step("usage", "agy-read")
            raw_agy = self._read_tool("agy", agy_cmd)
            if raw_agy is not None:
                self._raw_agy_accounts = raw_agy

    def tick(self) -> None:
        """Execute any due collection or refresh work for the current clock time."""
        with self._run_lock:
            common.beats.begin("usage")
            is_manual = False
            try:
                if self._kind == "readonly":
                    return

                now = float(self._clock())
                with self._lock:
                    is_manual = self._manual_pending
                    if is_manual:
                        self._manual_pending = False
                    read_due = is_manual or self._next_read_at is None or now >= self._next_read_at
                    agy_refresh_due = self._kind == "live" and (is_manual or now >= self._next_agy_refresh_at)
                    if not read_due and not agy_refresh_due:
                        return
                    self._in_pass = True

                cswap_cmd = _find_command("cswap", _TOOL_META["claude"]["env"])
                agy_cmd = _find_command("agy-swap", _TOOL_META["agy"]["env"])

                if read_due:
                    common.beats.step("usage", "cswap")
                    if cswap_cmd:
                        self._read_tool("claude", cswap_cmd)
                    else:
                        self._mark_absent("claude")

                if read_due or agy_refresh_due:
                    common.beats.step("usage", "agy-read")
                    if agy_cmd:
                        raw_agy = self._read_tool("agy", agy_cmd)
                        if raw_agy is not None:
                            self._raw_agy_accounts = raw_agy
                    else:
                        self._mark_absent("agy")
                        self._raw_agy_accounts = []

                if agy_refresh_due and agy_cmd:
                    self._run_agy_refresh(agy_cmd, is_manual)

                end_now = float(self._clock())
                with self._lock:
                    self._checked_at = end_now
                    if read_due:
                        self._next_read_at = end_now + READ_INTERVAL_SECONDS
            finally:
                with self._lock:
                    self._in_pass = False
                    if is_manual:
                        self._refreshing = False
                common.beats.end("usage")
