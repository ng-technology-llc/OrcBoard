"""Heartbeat table, thread liveness tracking, and lock tracker."""

import threading
import time

_clock = time.monotonic
_started_mono = time.monotonic()

DEFAULT_STEP_LIMIT = 300.0
DEFAULT_BETWEEN_ROUNDS_LIMIT = 300.0
WATCH_FIRST_ROUND_LIMIT = 1200.0  # Leader ruling: first-round max * 1.5, >= 1200s (30s * 1.5 = 45s -> 1200s)
LOCK_HELD_LIMIT = 300.0

KNOWN_THREADS = (
    "poll",
    "watch",
    "brief",
    "infer",
    "reply-summary",
    "ci-queue",
    "resources-background",
    "usage",
    "owner-nudge",
    "web-push",
    "machines",
    "remote-send",
    "lead-wake",
    "lead-monitor",
)

THREAD_LIMITS = {
    "poll": {"step": 300.0, "between_rounds": 302.0},
    "watch": {"step": 300.0, "between_rounds": 330.0, "first_round_step": 1200.0},
    "brief": {"step": 300.0, "between_rounds": 302.0},
    "infer": {"step": 300.0, "between_rounds": 302.0},
    "reply-summary": {"step": 300.0, "between_rounds": None},
    "ci-queue": {"step": 300.0, "between_rounds": 301.0},
    "resources-background": {"step": 300.0, "between_rounds": 330.0},
    "usage": {"step": 500.0, "between_rounds": 501.0},
    "owner-nudge": {"step": 300.0, "between_rounds": 360.0},
    "web-push": {"step": 120.0, "between_rounds": 180.0},  # up to 10 devices at 15 s each (#2554)
    "machines": {"step": 60.0, "between_rounds": 90.0},  # each machine at most 8 s, 30 s between rounds (#2612)
    "remote-send": {"step": 30.0, "between_rounds": 30.0},  # a round only hands sends to its pool, 1 s apart (#2622)
    "lead-wake": {"step": 300.0, "between_rounds": 120.0},  # wakes wait outside rounds on events or 15 s timeout (#247)
    "lead-monitor": {"step": 300.0, "between_rounds": 120.0},  # async monitor runs ephemeral cross-model inspect (#250)
}


class _ThreadState:
    def __init__(self, name: str, limits: dict):
        self.name = name
        self.limits = limits
        self.in_round = False
        self.step = ""
        self.step_started_at = 0.0
        self.round_started_at = 0.0
        self.last_round_ended_at = _clock()
        self.round_count = 0


_LOCK = threading.Lock()
_STATES: dict[str, _ThreadState] = {}
_MAIN_LOCK = None


def _init_states():
    global _STATES
    now = _clock()
    _STATES = {}
    for name in KNOWN_THREADS:
        state = _ThreadState(name, THREAD_LIMITS.get(name, {}))
        state.last_round_ended_at = now
        _STATES[name] = state


_init_states()


def register_main_lock(lock):
    global _MAIN_LOCK
    _MAIN_LOCK = lock


def get_lock_status(lock=None) -> tuple[str | None, float]:
    target = lock if lock is not None else _MAIN_LOCK
    if target is None:
        return None, 0.0
    if hasattr(target, "holder") and hasattr(target, "held_seconds"):
        return target.holder, target.held_seconds
    if hasattr(target, "locked") and target.locked():
        return "unknown", 0.0
    return None, 0.0


def reset():
    """Reset all states for testing."""
    global _started_mono
    with _LOCK:
        _started_mono = _clock()
        _init_states()


def _get_or_create_state(thread: str) -> _ThreadState:
    if thread not in _STATES:
        limits = THREAD_LIMITS.get(thread, {"step": DEFAULT_STEP_LIMIT, "between_rounds": DEFAULT_BETWEEN_ROUNDS_LIMIT})
        state = _ThreadState(thread, limits)
        state.last_round_ended_at = _clock()
        _STATES[thread] = state
    return _STATES[thread]


def begin(thread: str = None, step: str = ""):
    """One round begins for the given thread."""
    t_name = thread or threading.current_thread().name
    now = _clock()
    with _LOCK:
        st = _get_or_create_state(t_name)
        st.in_round = True
        st.step = step
        st.step_started_at = now
        st.round_started_at = now


def step(thread: str = None, step: str = ""):
    """Thread enters the next step."""
    t_name = thread or threading.current_thread().name
    now = _clock()
    with _LOCK:
        st = _get_or_create_state(t_name)
        if not st.in_round:
            st.in_round = True
            st.round_started_at = now
        st.step = step
        st.step_started_at = now


def end(thread: str = None):
    """One round ends for the given thread."""
    t_name = thread or threading.current_thread().name
    now = _clock()
    with _LOCK:
        st = _get_or_create_state(t_name)
        st.in_round = False
        st.step = ""
        st.last_round_ended_at = now
        st.round_count += 1


def started_seconds() -> float:
    return max(0.0, _clock() - _started_mono)


def snapshot() -> dict[str, dict]:
    """Return a point-in-time view of all threads."""
    now = _clock()
    res = {}
    with _LOCK:
        for name, st in _STATES.items():
            limits = st.limits or THREAD_LIMITS.get(name, {})
            if st.in_round:
                if name == "watch" and st.round_count == 0:
                    limit_sec = float(limits.get("first_round_step", WATCH_FIRST_ROUND_LIMIT))
                else:
                    limit_sec = float(limits.get("step", DEFAULT_STEP_LIMIT))
                step_sec = max(0.0, now - st.step_started_at)
                since_end = max(0.0, now - st.last_round_ended_at) if st.round_count > 0 else 0.0
                stalled = step_sec > limit_sec
                state = "stalled" if stalled else "ok"
            else:
                between_limit = limits.get("between_rounds")
                if between_limit is not None:
                    limit_sec = float(between_limit)
                    if st.round_count > 0:
                        since_end = max(0.0, now - st.last_round_ended_at)
                        stalled = since_end > limit_sec
                    else:
                        since_end = 0.0
                        stalled = False
                else:
                    limit_sec = float(limits.get("step", DEFAULT_STEP_LIMIT))
                    since_end = max(0.0, now - st.last_round_ended_at) if st.round_count > 0 else 0.0
                    stalled = False
                step_sec = 0.0
                state = "stalled" if stalled else "waiting"

            res[name] = {
                "name": name,
                "in_round": st.in_round,
                "state": state,
                "step": st.step,
                "step_seconds": step_sec,
                "since_round_end_seconds": since_end,
                "limit_seconds": limit_sec,
                "round_count": st.round_count,
                "step_started_at": st.step_started_at,
                "last_round_ended_at": st.last_round_ended_at,
            }
    return res


class TrackedLock:
    """A thin wrapper around threading.Lock tracking the holding thread and elapsed time."""

    def __init__(self):
        self._lock = threading.Lock()
        self._holder = None
        self._held_since = None
        self._state_lock = threading.Lock()
        register_main_lock(self)

    def acquire(self, blocking=True, timeout=-1):
        if timeout is None or timeout < 0:
            got = self._lock.acquire(blocking)
        else:
            got = self._lock.acquire(blocking, timeout)
        if got:
            now = _clock()
            with self._state_lock:
                self._holder = threading.current_thread().name
                self._held_since = now
        return got

    def release(self):
        with self._state_lock:
            self._holder = None
            self._held_since = None
        self._lock.release()

    def locked(self):
        return self._lock.locked()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.release()

    @property
    def holder(self) -> str | None:
        with self._state_lock:
            return self._holder

    @property
    def held_seconds(self) -> float:
        with self._state_lock:
            if self._holder is None or self._held_since is None:
                return 0.0
            return max(0.0, _clock() - self._held_since)
