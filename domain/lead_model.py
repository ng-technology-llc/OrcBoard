"""Lead model tracking: records when a project lead's model changes."""

from __future__ import annotations

from common.timefmt import _utc_z


def _to_iso(ts):
    if isinstance(ts, str):
        return ts
    try:
        return _utc_z(float(ts or 0))
    except (ValueError, TypeError):
        return _utc_z(0)


def record_lead_model(tracker, wid, model, now):
    """Record the moment a workspace lead's model changes.

    Returns the ISO 8601 timestamp (model_since) when the current model began.
    If the model has not changed, the earliest recorded timestamp is preserved.

    When the model changes, the model it replaces is kept as ``prev`` (#1179) so the
    page can tell a real change from a first sighting. ``prev`` is kept until the
    next change; a first sighting has no ``prev``.
    """
    if tracker is None:
        return _to_iso(now)

    if not hasattr(tracker, "lead_models") or tracker.lead_models is None:
        tracker.lead_models = {}

    entry = tracker.lead_models.get(wid)
    current_iso = _to_iso(now)

    if not isinstance(entry, dict):
        tracker.lead_models[wid] = {"model": model, "since": current_iso}
        return current_iso

    if entry.get("model") != model:
        # 旧模型名为空（未知）时不覆盖已记下的 prev，避免 A → 未知 → B 丢掉 A
        prev = entry.get("model") or entry.get("prev")
        tracker.lead_models[wid] = {"model": model, "since": current_iso}
        if prev:
            tracker.lead_models[wid]["prev"] = prev
        return current_iso

    since = entry.get("since")
    if not isinstance(since, str) or not since:
        since = current_iso
        tracker.lead_models[wid]["since"] = since

    return since


def lead_model_prev(tracker, wid):
    """The model the lead changed from (#1179), or None when it has never changed."""
    if tracker is None:
        return None
    entry = (getattr(tracker, "lead_models", None) or {}).get(wid)
    if not isinstance(entry, dict):
        return None
    prev = entry.get("prev")
    return prev if isinstance(prev, str) and prev else None
