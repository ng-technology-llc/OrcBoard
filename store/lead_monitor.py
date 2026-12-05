"""Isolated state persistence for layer-1 lead monitor (#249).

Persists alert acknowledgements, ignored items, and layer-1 metric snapshots
under ~/.local/state/orcboard/lead-monitor/ (or an injected state_dir).
Never writes to any git checkout, .claude/coord/, or store/db.py.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LOG = logging.getLogger("store.lead_monitor")

ENV_MONITOR_DIR = "ORCBOARD_LEAD_MONITOR_DIR"
ENV_STATE_PATH = "ORCBOARD_STATE"
STATE_VERSION = 1

_lock = threading.RLock()


def default_state_dir(state_dir: Path | str | None = None) -> Path:
    """Resolve the lead-monitor persistence directory, supporting explicit injection."""
    if state_dir is not None:
        return Path(state_dir).expanduser()
    env_monitor = os.environ.get(ENV_MONITOR_DIR)
    if env_monitor:
        return Path(env_monitor).expanduser()
    env_state = os.environ.get(ENV_STATE_PATH)
    if env_state:
        return Path(env_state).expanduser().parent / "lead-monitor"
    return Path.home() / ".local" / "state" / "orcboard" / "lead-monitor"


def _utc_now_z(now: Any = None) -> str:
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return datetime.fromtimestamp(float(now), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(now, datetime):
        dt = now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(now, str) and now.strip():
        return now.strip()
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def project_state_path(project: str, state_dir: Path | str | None = None) -> Path:
    """Map project identifier safely to a deterministic JSON path inside state_dir."""
    name = str(project or "").strip()
    if not name:
        raise ValueError("project must be a non-empty string")
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")[:48] or "project"
    digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:12]
    return default_state_dir(state_dir) / f"{slug}-{digest}.json"


def _empty_state(project: str) -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "project": project,
        "acknowledged": {},
        "ignored": {},
        "snapshot": None,
        "updated_at": None,
    }


def _normalize_state(project: str, data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        return _empty_state(project)
    ack = data.get("acknowledged")
    ign = data.get("ignored")
    snap = data.get("snapshot")
    return {
        "version": STATE_VERSION,
        "project": str(data.get("project") or project),
        "acknowledged": dict(ack) if isinstance(ack, dict) else {},
        "ignored": dict(ign) if isinstance(ign, dict) else {},
        "snapshot": dict(snap) if isinstance(snap, dict) else None,
        "updated_at": data.get("updated_at") if isinstance(data.get("updated_at"), str) else None,
    }


def _ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def _write_json_atomic(path: Path, data: Mapping[str, Any]) -> None:
    _ensure_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.stem}-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


def load_state(project: str, state_dir: Path | str | None = None) -> dict[str, Any]:
    """Load persisted lead-monitor state for project; returns empty state if absent."""
    path = project_state_path(project, state_dir=state_dir)
    with _lock:
        if not path.is_file():
            return _empty_state(project)
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            LOG.warning("Failed to read lead-monitor state %s: %s", path.name, exc)
            return _empty_state(project)
        return _normalize_state(project, data)


def save_state(
    project: str,
    state: Mapping[str, Any],
    *,
    state_dir: Path | str | None = None,
    now: Any = None,
) -> Path:
    """Persist normalized lead-monitor state atomically to state_dir."""
    path = project_state_path(project, state_dir=state_dir)
    normalized = _normalize_state(project, state)
    normalized["updated_at"] = _utc_now_z(now)
    with _lock:
        _write_json_atomic(path, normalized)
    return path


def _reason_fingerprints(snapshot: Mapping[str, Any] | None) -> dict[str, str]:
    if not isinstance(snapshot, Mapping):
        return {}
    items = snapshot.get("raw_reasons")
    if not isinstance(items, list):
        items = snapshot.get("reasons")
    if not isinstance(items, list):
        return {}
    out: dict[str, str] = {}
    for entry in items:
        if isinstance(entry, Mapping) and entry.get("key"):
            fp = entry.get("fingerprint")
            if isinstance(fp, str) and fp:
                out[str(entry["key"])] = fp
    return out


def _reconcile_entries(
    entries: dict[str, Any],
    raw_by_key: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    kept: dict[str, Any] = {}
    for key, meta in entries.items():
        if key not in raw_by_key:
            continue
        recorded_fp = meta.get("fingerprint") if isinstance(meta, Mapping) else None
        current_fp = raw_by_key[key].get("fingerprint")
        if recorded_fp and current_fp and str(recorded_fp) != str(current_fp):
            continue
        kept[key] = dict(meta) if isinstance(meta, Mapping) else {}
    return kept


def save_snapshot(
    project: str,
    snapshot: Mapping[str, Any],
    *,
    state_dir: Path | str | None = None,
    now: Any = None,
) -> dict[str, Any]:
    """Persist the latest layer-1 snapshot and reset recovered/changed ignores & acks."""
    with _lock:
        state = load_state(project, state_dir=state_dir)
        raw_items = snapshot.get("raw_reasons")
        if not isinstance(raw_items, list):
            raw_items = snapshot.get("reasons")
        if isinstance(raw_items, list):
            raw_by_key = {
                str(r["key"]): r
                for r in raw_items
                if isinstance(r, Mapping) and r.get("key")
            }
            state["ignored"] = _reconcile_entries(state["ignored"], raw_by_key)
            state["acknowledged"] = _reconcile_entries(state["acknowledged"], raw_by_key)
        state["snapshot"] = dict(snapshot)
        save_state(project, state, state_dir=state_dir, now=now or snapshot.get("checked_at"))
        return state


def get_snapshot(project: str, state_dir: Path | str | None = None) -> dict[str, Any] | None:
    """Return the persisted layer-1 snapshot for project, or None."""
    return load_state(project, state_dir=state_dir).get("snapshot")


def get_ignored(project: str, state_dir: Path | str | None = None) -> dict[str, Any]:
    """Return active ignored reason entries for project."""
    return dict(load_state(project, state_dir=state_dir).get("ignored") or {})


def get_acknowledged(project: str, state_dir: Path | str | None = None) -> dict[str, Any]:
    """Return active acknowledged alert entries for project."""
    return dict(load_state(project, state_dir=state_dir).get("acknowledged") or {})


def ignore_alert(
    project: str,
    reason_key: str | None = None,
    *,
    fingerprint: str | None = None,
    by: str | None = None,
    now: Any = None,
    state_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Ignore one reason_key (or all active reasons in snapshot when omitted)."""
    with _lock:
        state = load_state(project, state_dir=state_dir)
        snap = state.get("snapshot")
        fps = _reason_fingerprints(snap)
        ts = _utc_now_z(now)

        if reason_key is not None:
            keys = [str(reason_key)]
        elif isinstance(snap, Mapping):
            keys = [
                str(r["key"])
                for r in (snap.get("reasons") or snap.get("raw_reasons") or ())
                if isinstance(r, Mapping) and r.get("key")
            ]
        else:
            keys = []

        for key in keys:
            entry: dict[str, Any] = {"ignored_at": ts}
            fp = fingerprint if (fingerprint is not None and key == reason_key) else fps.get(key)
            if fp:
                entry["fingerprint"] = fp
            if by:
                entry["by"] = str(by)
            state["ignored"][key] = entry

        if isinstance(snap, dict) and keys:
            raw_list = snap.get("raw_reasons") if isinstance(snap.get("raw_reasons"), list) else snap.get("reasons")
            if isinstance(raw_list, list):
                ignored_keys = set(state["ignored"])
                active = [dict(r) for r in raw_list if isinstance(r, Mapping) and str(r.get("key")) not in ignored_keys]
                suppressed = [dict(r) for r in raw_list if isinstance(r, Mapping) and str(r.get("key")) in ignored_keys]
                snap["reasons"] = active
                snap["suppressed_reasons"] = suppressed
                snap["active_ignored"] = dict(state["ignored"])
                rank = {"normal": 0, "amber": 1, "red": 2}
                best = "normal"
                for r in active:
                    lvl = str(r.get("level") or "normal")
                    if rank.get(lvl, 0) > rank.get(best, 0):
                        best = lvl
                snap["level"] = best

        save_state(project, state, state_dir=state_dir, now=ts)
        return state


def unignore_alert(
    project: str,
    reason_key: str | None = None,
    *,
    state_dir: Path | str | None = None,
    now: Any = None,
) -> dict[str, Any]:
    """Remove one ignored reason_key (or all when omitted)."""
    with _lock:
        state = load_state(project, state_dir=state_dir)
        if reason_key is None:
            state["ignored"] = {}
        else:
            state["ignored"].pop(str(reason_key), None)
        save_state(project, state, state_dir=state_dir, now=now)
        return state


def acknowledge_alert(
    project: str,
    reason_keys: str | Sequence[str] | Iterable[str] | None = None,
    *,
    by: str | None = None,
    now: Any = None,
    state_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Record acknowledgement for one/many reason keys (or all active snapshot reasons)."""
    with _lock:
        state = load_state(project, state_dir=state_dir)
        snap = state.get("snapshot")
        fps = _reason_fingerprints(snap)
        ts = _utc_now_z(now)

        if isinstance(reason_keys, str):
            keys = [reason_keys]
        elif reason_keys is not None:
            keys = [str(k) for k in reason_keys if k]
        elif isinstance(snap, Mapping):
            keys = [
                str(r["key"])
                for r in (snap.get("reasons") or snap.get("raw_reasons") or ())
                if isinstance(r, Mapping) and r.get("key")
            ]
        else:
            keys = []

        for key in keys:
            entry: dict[str, Any] = {"acknowledged_at": ts}
            if key in fps:
                entry["fingerprint"] = fps[key]
            if by:
                entry["by"] = str(by)
            state["acknowledged"][key] = entry

        save_state(project, state, state_dir=state_dir, now=ts)
        return state


def list_states(state_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """Return all persisted project states under state_dir."""
    directory = default_state_dir(state_dir)
    if not directory.is_dir():
        return []
    out: list[dict[str, Any]] = []
    with _lock:
        for path in sorted(directory.glob("*.json")):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError):
                continue
            if isinstance(data, dict) and data.get("project"):
                out.append(_normalize_state(str(data["project"]), data))
    return out
