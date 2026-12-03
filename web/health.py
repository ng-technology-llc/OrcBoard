"""Health endpoint payload generator without acquiring poller.lock."""

import common.beats as beats
import store.db as store_db


def health_payload(poller=None) -> dict:
    """Return health status without taking poller.lock."""
    snap = beats.snapshot()
    lock_obj = getattr(poller, "lock", None)
    holder, held_sec = beats.get_lock_status(lock_obj)

    try:
        store_status = store_db.status()
    except Exception:
        store_status = "error"

    any_stalled = False
    threads_out = {}
    for name in beats.KNOWN_THREADS:
        info = snap.get(name, {
            "state": "waiting",
            "step": "",
            "step_seconds": 0.0,
            "since_round_end_seconds": 0.0,
            "limit_seconds": 300.0,
        })
        if info["state"] == "stalled":
            any_stalled = True
        threads_out[name] = {
            "state": info["state"],
            "step": info["step"],
            "step_seconds": round(info["step_seconds"], 2) if info["step_seconds"] is not None else 0.0,
            "since_round_end_seconds": round(info["since_round_end_seconds"], 2) if info["since_round_end_seconds"] is not None else 0.0,
            "limit_seconds": float(info["limit_seconds"]),
        }

    for name, info in snap.items():
        if info["state"] == "stalled":
            any_stalled = True

    lock_stalled = holder is not None and held_sec > beats.LOCK_HELD_LIMIT
    ok = (not any_stalled) and (not lock_stalled)

    return {
        "ok": ok,
        "threads": threads_out,
        "lock": {
            "holder": holder,
            "held_seconds": round(held_sec, 2),
        },
        "store": store_status,
        "started_seconds": round(beats.started_seconds(), 2),
    }
