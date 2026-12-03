"""State file persistence and tracker loading."""

import hashlib
import json
import logging
import os
import time
from pathlib import Path

from store.tracker import PART_KEYS, Tracker

LOG = logging.getLogger("store.state")

STATE_PATH = Path(os.environ.get("ORCBOARD_STATE", "~/.local/state/orcboard/state.json")).expanduser()

TIME_READINGS_SAVE_INTERVAL = 60
_TIME_READING_KEYS = ("workspace_seen", "models")

PARTS_LAYOUT_KEY = "parts_layout"
PARTS_LAYOUT = 1

_last_saved_hash = None
_last_saved_readings_hash = None
_last_saved_path = None
_last_saved_at = None
_last_parts_path = None
_last_part_hashes = {}


def parts_dir(path=None):
    """Return the `<stem>.parts` directory alongside `path` (defaults to `STATE_PATH`)."""
    target = Path(STATE_PATH if path is None else path)
    return target.parent / f"{target.stem}.parts"


def _read_part(part_path):
    """Read one JSON part file; return `(True, value)` or `(False, None)` when missing or unreadable."""
    try:
        return True, json.loads(part_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False, None
    except (OSError, ValueError) as exc:
        LOG.warning("Failed to read state part %s: %s", part_path.name, exc)
        return False, None


def read_saved(path=None):
    """Read `path` (defaults to `STATE_PATH`) and merge `parts_dir(path)` according to the layout marker."""
    target = Path(STATE_PATH if path is None else path)
    raw = json.loads(target.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"state file must contain a JSON object: {target}")
    # Only trust parts over main keys when the main file carries the parts_layout marker, so rollbacks keep main values.
    marked = bool(raw.pop(PARTS_LAYOUT_KEY, None))
    pdir = parts_dir(target)
    if not pdir.is_dir():
        return raw
    for key in PART_KEYS:
        if not marked and key in raw:
            continue
        ok, value = _read_part(pdir / f"{key}.json")
        if ok:
            raw[key] = value
    return raw


def load_tracker():
    try:
        raw = read_saved()
        tr = Tracker(raw)
        tr.reply_summaries = raw.get("reply_summaries", {})
        tr.auto_notify = raw.get("auto_notify") if isinstance(raw.get("auto_notify"), dict) else None  # #491
        tr.owner_nudge = raw.get("owner_nudge") if isinstance(raw.get("owner_nudge"), dict) else None  # #2203
        tr.web_push = raw.get("web_push") if isinstance(raw.get("web_push"), dict) else None  # #2554
        return tr
    except (OSError, ValueError):
        tr = Tracker()
        tr.reply_summaries = {}
        tr.auto_notify = None
        tr.owner_nudge = None
        tr.web_push = None
        return tr


def _sha256_json(obj):
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False).encode("utf-8")).hexdigest()


def _build_save_data(tracker):
    tracker.prune_lead_answers(time.time())
    if hasattr(tracker, "prune_owner_seen"):
        tracker.prune_owner_seen()
    data = tracker.to_dict()
    if hasattr(tracker, "reply_summaries") and tracker.reply_summaries is not None:
        data["reply_summaries"] = dict(list(tracker.reply_summaries.items())[-200:])
    if getattr(tracker, "auto_notify", None) is not None:
        data["auto_notify"] = tracker.auto_notify  # the switch and what was sent, so a restart neither resends nor forgets (#491)
    if getattr(tracker, "owner_nudge", None) is not None:
        data["owner_nudge"] = tracker.owner_nudge  # pushed items and daily count (#2203)
    if getattr(tracker, "web_push", None) is not None:
        data["web_push"] = tracker.web_push  # pushed items and last send, so a restart neither resends nor resets the gap (#2554)
    return data


def _write_atomic(path, text, tmp_path):
    """Write `text` to `tmp_path` and atomically replace `path`; clean up temp file on failure."""
    try:
        tmp_path.write_text(text, encoding="utf-8")
        tmp_path.replace(path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise


def _sync_parts(target, part_texts, part_hashes):
    """Write changed or missing PART_KEYS files to `parts_dir(target)` and delete omitted ones."""
    global _last_parts_path
    if _last_parts_path != target:
        _last_part_hashes.clear()
        _last_parts_path = target
    pdir = parts_dir(target)
    for key in PART_KEYS:
        part_path = pdir / f"{key}.json"
        if key not in part_texts:
            part_path.unlink(missing_ok=True)
            _last_part_hashes.pop(key, None)
            continue
        part_hash = part_hashes[key]
        if _last_part_hashes.get(key) == part_hash and part_path.is_file():
            continue
        pdir.mkdir(parents=True, exist_ok=True)
        _write_atomic(part_path, part_texts[key], pdir / f"{key}.json.tmp")
        _last_part_hashes[key] = part_hash


def _note_auto_notify_mirror(data):
    if "auto_notify" in data and isinstance(data["auto_notify"], dict):
        try:
            import store.db as store_db
            # Only noted here: the caller may hold poller.lock, so the commit waits for store_db.flush_mirror().
            store_db.note_mirror_hash(store_db.hash_auto_notify(data["auto_notify"]))
        except Exception:
            pass


def save_tracker(tracker):
    global _last_saved_hash, _last_saved_readings_hash, _last_saved_path, _last_saved_at
    data = _build_save_data(tracker)
    part_texts = {
        key: json.dumps(data[key], ensure_ascii=False)
        for key in PART_KEYS
        if key in data
    }
    part_hashes = {
        key: hashlib.sha256(text.encode("utf-8")).hexdigest()
        for key, text in part_texts.items()
    }
    small_important = {
        k: v for k, v in data.items()
        if k not in _TIME_READING_KEYS and k not in PART_KEYS
    }
    important_hash = _sha256_json({"small": small_important, "parts": part_hashes})

    now = time.monotonic()
    target = Path(STATE_PATH)
    pdir = parts_dir(target)
    missing_part = any(key in data and not (pdir / f"{key}.json").is_file() for key in PART_KEYS)
    unchanged_important = (
        _last_saved_path == target
        and target.exists()
        and not missing_part
        and important_hash == _last_saved_hash
    )
    if unchanged_important and _last_saved_at is not None and 0 <= now - _last_saved_at < TIME_READINGS_SAVE_INTERVAL:
        return

    readings_hash = _sha256_json({k: data[k] for k in _TIME_READING_KEYS if k in data})
    if unchanged_important and readings_hash == _last_saved_readings_hash:
        return

    # Write/delete parts before the main file so a crash before main leaves new parts intact for marked layouts
    # and falls back to the unmarked main file during migration.
    _sync_parts(target, part_texts, part_hashes)

    main_data = {k: v for k, v in data.items() if k not in PART_KEYS}
    main_data[PARTS_LAYOUT_KEY] = PARTS_LAYOUT
    content = json.dumps(main_data, ensure_ascii=False)
    target.parent.mkdir(parents=True, exist_ok=True)
    _write_atomic(target, content, target.with_suffix(".tmp"))
    _last_saved_hash = important_hash
    _last_saved_readings_hash = readings_hash
    _last_saved_path = target
    _last_saved_at = now

    _note_auto_notify_mirror(data)

_exported = (save_tracker, load_tracker, STATE_PATH)
