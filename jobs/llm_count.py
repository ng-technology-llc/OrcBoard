"""LLM call cost and duration tracking."""

import infer

# Ensure Cost objects carry call seconds without relying on module-global state
_orig_infer_wrap_cost = infer._wrap_cost


def _wrap_cost_with_seconds(meta):
    c = _orig_infer_wrap_cost(meta)
    c.seconds = float(meta.get("seconds") or 0.0)
    return c


infer._wrap_cost = _wrap_cost_with_seconds


def _count_llm_call(tracker, cost_or_meta, chosen_model, today, seconds=None, job=None):
    calls = getattr(cost_or_meta, "calls", None)
    if not calls and isinstance(cost_or_meta, dict):
        calls = cost_or_meta.get("calls")
    fallback = getattr(cost_or_meta, "fallback", None)
    if fallback is None and isinstance(cost_or_meta, dict):
        fallback = cost_or_meta.get("fallback")

    if isinstance(cost_or_meta, dict) and "seconds" in cost_or_meta:
        actual_seconds = float(cost_or_meta.get("seconds") or 0.0)
    elif hasattr(cost_or_meta, "seconds"):
        actual_seconds = float(getattr(cost_or_meta, "seconds", 0.0) or 0.0)
    else:
        actual_seconds = float(seconds or 0.0)

    if calls:
        for mid, c in calls:
            if fallback and mid == fallback.get("from"):
                tracker.count_call(c, today, model=mid, seconds=0.0, job=job, failed=True, error=fallback.get("error"))
            else:
                tracker.count_call(c, today, model=mid, seconds=actual_seconds, job=job)
    else:
        c = float(cost_or_meta) if isinstance(cost_or_meta, (int, float)) else 0.0
        tracker.count_call(c, today, model=chosen_model, seconds=actual_seconds, job=job)

_exported = (_orig_infer_wrap_cost, _wrap_cost_with_seconds, _count_llm_call)
