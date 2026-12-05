"""Watchdog thread for background thread liveness and big-lock monitoring."""

import sys
import threading
import traceback

import common.beats as beats
import jobs.timing


def dump_thread_stack(thread_name: str, max_frames: int = 30):
    """Print the calling stack for thread_name without locals or expressions."""
    target_ident = None
    for th in threading.enumerate():
        if th.name == thread_name:
            target_ident = th.ident
            break
    if target_ident is None:
        return
    frames = sys._current_frames()
    frame = frames.get(target_ident)
    if frame is None:
        return
    summaries = traceback.extract_stack(frame, limit=max_frames)
    for summary in summaries:
        jobs.timing.log_timing(f"  {summary.filename}:{summary.lineno} {summary.name}")


class Liveness(threading.Thread):
    """Monitors thread heartbeats and poller lock; logs stalls and stack traces."""

    def __init__(self, poller=None, interval: float = 30.0):
        super().__init__(name="liveness", daemon=True)
        self.poller = poller
        self.interval = interval
        self.running = True
        self._stop_event = threading.Event()
        self._stalled: dict[str, dict] = {}
        self._lock_held_reported = False

    def stop(self):
        self.running = False
        self._stop_event.set()

    def check_once(self):
        now = beats._clock()
        lock_obj = getattr(self.poller, "lock", None)
        holder, held_sec = beats.get_lock_status(lock_obj)
        snap = beats.snapshot()

        # 1. Big lock held > 300s
        if holder and held_sec > beats.LOCK_HELD_LIMIT:
            if not self._lock_held_reported:
                step_name = snap.get(holder, {}).get("step", "")
                jobs.timing.log_timing(f"lock held by {holder} {int(held_sec)}s step={step_name}")
                dump_thread_stack(holder)
                self._lock_held_reported = True
        elif not holder or held_sec <= beats.LOCK_HELD_LIMIT:
            self._lock_held_reported = False

        # 2. Check recovery from previous stall first
        stalled_names = list(self._stalled.keys())
        for name in stalled_names:
            stalled_data = self._stalled[name]
            info = snap.get(name)
            is_recovered = False
            if info is None or info["state"] != "stalled":
                is_recovered = True
            elif info["in_round"] != stalled_data["in_round"]:
                is_recovered = True
            elif info["step"] != stalled_data["step"]:
                is_recovered = True
            elif info.get("step_started_at") != stalled_data.get("step_started_at"):
                is_recovered = True

            if is_recovered:
                self._stalled.pop(name)
                total_dur = max(0.0, now - stalled_data["t0"])
                jobs.timing.log_timing(f"stall over {name} after {int(total_dur)}s")

        # 3. Check stalled threads
        for name, info in snap.items():
            if info["state"] == "stalled":
                if name not in self._stalled:
                    dur = info["step_seconds"] if info["in_round"] else info["since_round_end_seconds"]
                    t0 = now - dur
                    self._stalled[name] = {
                        "t0": t0,
                        "step": info["step"],
                        "in_round": info["in_round"],
                        "step_started_at": info.get("step_started_at"),
                        "last_round_ended_at": info.get("last_round_ended_at"),
                    }
                    lock_info = f"{holder}/{int(held_sec)}s" if holder else "none"
                    jobs.timing.log_timing(f"stall {name} {int(dur)}s step={info['step']} lock={lock_info}")
                    dump_thread_stack(name)

    def run(self):
        while self.running and not self._stop_event.wait(timeout=self.interval):
            try:
                self.check_once()
            except Exception:
                pass
