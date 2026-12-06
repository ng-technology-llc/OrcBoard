"""Persistent database storage layer, run ledger, and auto-notify records (#783).

Contract:
- board.db: 0600 permissions, WAL mode, synchronous=FULL.
- Single long-lived write connection protected by internal lock. Reads are short-lived.
- Meta and notify tables: meta (runs, mirror, schema_version), notify (auto-notify records).
- Startup corruption recovery: quarantines corrupt db to board.db.corrupt-*, creates fresh db,
  imports auto_notify from state.json, status is 'fresh_after_corrupt'.
- Degraded mode: handles read-only db or unwritable disk without crash, status is 'degraded'.
- Merges auto_notify from state.json on hash mismatch.
- Daily snapshots via sqlite3 Connection.backup, retaining 3 backups verified by PRAGMA quick_check.
"""

from __future__ import annotations

import atexit
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import stat
import threading
import time
from pathlib import Path

import store.state

LOG = logging.getLogger("store.db")

KEEP_RECENT = 30
KEEP_BACKUPS = 3
RUNS_LIMIT = 200

_lock = threading.RLock()
_current_db_path: Path | None = None
_write_conn: sqlite3.Connection | None = None
_status: str = "ok"
_degraded_notify_cache: dict | None = None
_last_saved_notify_hash: str | None = None
# The hash of state.json's auto_notify key that save_tracker last wrote, waiting to be committed to meta.mirror.
# save_tracker runs inside poller.lock, so it only notes the hash here under this small lock (never held across a
# commit); flush_mirror() commits it after the caller has left the big lock.
_mirror_pending_lock = threading.Lock()
_pending_mirror_hash: str | None = None
# Bumped by every open_db: the outbox recovers its "sending" rows once per generation (#872).
_generation = 0
_opened_lazily = False
# While no database can be written (degraded), the outbox lives here and is lost on restart (E.9).
_mem_outbox: dict[str, dict] = {}
_mem_lead_wake_state: dict[str, tuple[object, float]] = {}
_mem_lead_wake_dedup: dict[str, dict] = {}
_mem_handover_suppression: dict[str, dict] = {}

DEFAULT_HANDOVER_TTL_SECONDS = 300.0
KEEP_LEAD_WAKE_DEDUP = 5000


def get_db_path(custom_path: str | Path | None = None) -> Path:
    if custom_path is not None:
        return Path(custom_path).expanduser().resolve()
    return store.state.STATE_PATH.parent / "board.db"


def __getattr__(name: str):
    if name == "DB_PATH":
        return get_db_path()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def status() -> str:
    with _lock:
        return _status


def hash_auto_notify(data: dict | None) -> str:
    if not isinstance(data, dict):
        return ""
    serialized = json.dumps(data, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def get_git_commit(root: Path | None = None) -> str | None:
    """Read commit SHA from .git/HEAD and refs without invoking subprocess."""
    if root is None:
        root = Path(__file__).resolve().parent.parent
    git_entry = root / ".git"
    if not git_entry.exists():
        return None
    try:
        if git_entry.is_file():
            content = git_entry.read_text(encoding="utf-8").strip()
            if not content.startswith("gitdir:"):
                return None
            git_dir = (git_entry.parent / content[7:].strip()).resolve()
        else:
            git_dir = git_entry.resolve()

        common_dir = git_dir
        commondir_file = git_dir / "commondir"
        if commondir_file.exists():
            c_path = commondir_file.read_text(encoding="utf-8").strip()
            common_dir = (git_dir / c_path).resolve()

        head_file = git_dir / "HEAD"
        if not head_file.exists():
            return None
        head_content = head_file.read_text(encoding="utf-8").strip()
        if not head_content.startswith("ref:"):
            if len(head_content) == 40:
                return head_content
            return None

        ref_path = head_content[4:].strip()

        # Check in git_dir
        target = git_dir / ref_path
        if target.exists():
            return target.read_text(encoding="utf-8").strip()

        # Check in common_dir
        target = common_dir / ref_path
        if target.exists():
            return target.read_text(encoding="utf-8").strip()

        # Check packed-refs
        packed = common_dir / "packed-refs"
        if packed.exists():
            for line in packed.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith(("#", "^")) and line.endswith(" " + ref_path):
                    return line.split()[0]
    except Exception:
        return None
    return None


def _check_db_integrity(db_path: Path) -> tuple[bool, bool]:
    """Returns (accessible, is_ok).
    accessible: True if the file could be read as an SQLite database.
    is_ok: True if PRAGMA quick_check returned 'ok'.
    """
    try:
        conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
        try:
            cur = conn.execute("PRAGMA quick_check")
            row = cur.fetchone()
            return (True, bool(row and row[0] == "ok"))
        finally:
            conn.close()
    except sqlite3.OperationalError:
        # Cannot open database file (e.g. read-only permissions on dir/shm)
        return (False, False)
    except sqlite3.DatabaseError:
        # SQLite database corrupted or invalid format
        return (True, False)
    except Exception:
        # Cannot open (e.g. PermissionError)
        return (False, False)


def _init_tables(conn: sqlite3.Connection):
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    conn.execute("CREATE TABLE IF NOT EXISTS notify (key TEXT PRIMARY KEY, value TEXT)")
    # The outbox (#872): one row per message to type into a pane. status is a column so a transition can be a
    # compare-and-set; the rest of the item lives in data (JSON). rowid keeps the order the items came in.
    conn.execute(
        "CREATE TABLE IF NOT EXISTS outbox ("
        "id TEXT PRIMARY KEY, project TEXT NOT NULL, status TEXT NOT NULL, data TEXT NOT NULL)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS outbox_status ON outbox (status)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS lead_wake_state ("
        "key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS lead_wake_dedup ("
        "dedup_key TEXT PRIMARY KEY, project TEXT NOT NULL, kind TEXT NOT NULL, "
        "woken_at REAL NOT NULL, meta TEXT NOT NULL)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS lead_wake_dedup_at ON lead_wake_dedup (woken_at)")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS handover_suppression ("
        "project TEXT PRIMARY KEY, until_ts REAL NOT NULL, reason TEXT NOT NULL, started_at REAL NOT NULL)"
    )
    # Default schema version
    conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', '1')")
    conn.commit()


def merge_notify(db_data: dict | None, state_data: dict | None) -> dict:
    """Merge auto_notify state per issue 783 rules:
    - _last_sent: newer timestamp per pane
    - _told, _settled: union by (project, issue/request), newer at
    - _episodes: by (project, kind), newer at
    - _recent: union by id, sorted newest first, capped to KEEP_RECENT
    - _seq: max of both
    - deletions are not restored
    """
    db = db_data if isinstance(db_data, dict) else {}
    st = state_data if isinstance(state_data, dict) else {}

    merged: dict = {}

    # enabled
    if isinstance(st.get("enabled"), bool):
        merged["enabled"] = st["enabled"]
    elif isinstance(db.get("enabled"), bool):
        merged["enabled"] = db["enabled"]
    else:
        merged["enabled"] = True

    # _seq
    db_seq = db.get("seq") if isinstance(db.get("seq"), int) else 0
    st_seq = st.get("seq") if isinstance(st.get("seq"), int) else 0
    merged["seq"] = max(db_seq, st_seq)

    # _last_sent
    merged_last = dict(db.get("last_sent") or {})
    for pane, at in (st.get("last_sent") or {}).items():
        if pane not in merged_last or (at is not None and (merged_last[pane] is None or at > merged_last[pane])):
            merged_last[pane] = at
    merged["last_sent"] = merged_last

    # _told: (project, issue) -> item
    told_map = {}
    for t in (db.get("told") or []):
        if isinstance(t, dict) and "project" in t and "issue" in t:
            told_map[(t["project"], t["issue"])] = dict(t)
    for t in (st.get("told") or []):
        if isinstance(t, dict) and "project" in t and "issue" in t:
            k = (t["project"], t["issue"])
            if k not in told_map or (t.get("at", 0) or 0) > (told_map[k].get("at", 0) or 0):
                told_map[k] = dict(t)
    merged["told"] = list(told_map.values())

    # _settled: (project, request) -> item
    settled_map = {}
    for s in (db.get("settled") or []):
        if isinstance(s, dict) and "project" in s and "request" in s:
            settled_map[(s["project"], s["request"])] = dict(s)
    for s in (st.get("settled") or []):
        if isinstance(s, dict) and "project" in s and "request" in s:
            k = (s["project"], s["request"])
            if k not in settled_map or (s.get("at", 0) or 0) > (settled_map[k].get("at", 0) or 0):
                settled_map[k] = dict(s)
    merged["settled"] = list(settled_map.values())

    # _episodes: (project, kind) -> item
    ep_map = {}
    for e in (db.get("episodes") or []):
        if isinstance(e, dict) and "project" in e and "kind" in e:
            ep_map[(e["project"], e["kind"])] = dict(e)
    for e in (st.get("episodes") or []):
        if isinstance(e, dict) and "project" in e and "kind" in e:
            k = (e["project"], e["kind"])
            if k not in ep_map or (e.get("at", 0) or 0) > (ep_map[k].get("at", 0) or 0):
                ep_map[k] = dict(e)
    merged["episodes"] = list(ep_map.values())

    # _recent: union by id, sorted by at descending, capped at KEEP_RECENT
    recent_map = {}
    for r in (db.get("recent") or []):
        if isinstance(r, dict) and "id" in r:
            recent_map[r["id"]] = dict(r)
    for r in (st.get("recent") or []):
        if isinstance(r, dict) and "id" in r:
            rid = r["id"]
            if rid not in recent_map or (r.get("at", 0) or 0) > (recent_map[rid].get("at", 0) or 0):
                recent_map[rid] = dict(r)
    sorted_recent = sorted(recent_map.values(), key=lambda r: r.get("at", 0) or 0, reverse=True)
    merged["recent"] = sorted_recent[:KEEP_RECENT]

    return merged


def open_db(path: str | Path | None = None) -> Path:
    """Open or initialize the database connection."""
    global _current_db_path, _write_conn, _status, _degraded_notify_cache, _last_saved_notify_hash
    global _generation, _opened_lazily

    _drop_pending_mirror()
    with _lock:
        _generation += 1
        _opened_lazily = False
        db_path = get_db_path(path)
        _current_db_path = db_path
        _degraded_notify_cache = None
        _last_saved_notify_hash = None
        _status = "ok"

        # Close existing connection if any
        if _write_conn is not None:
            try:
                _write_conn.close()
            except Exception:
                pass
            _write_conn = None

        was_corrupt = False
        if db_path.exists():
            accessible, is_ok = _check_db_integrity(db_path)
            if accessible and not is_ok:
                # Quarantine corrupt db
                ts = int(time.time())
                corrupt_path = db_path.parent / f"{db_path.name}.corrupt-{ts}"
                idx = 1
                while corrupt_path.exists():
                    corrupt_path = db_path.parent / f"{db_path.name}.corrupt-{ts}-{idx}"
                    idx += 1
                try:
                    db_path.rename(corrupt_path)
                    for ext in ("-wal", "-shm"):
                        sidecar = db_path.parent / f"{db_path.name}{ext}"
                        if sidecar.exists():
                            sidecar.rename(db_path.parent / f"{corrupt_path.name}{ext}")
                    LOG.warning("Quarantined corrupt database to %s", corrupt_path)
                except Exception as e:
                    LOG.error("Failed to quarantine corrupt db: %s", e)
                was_corrupt = True

        try:
            db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(db_path), check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")
            try:
                conn.execute("PRAGMA fullfsync=1")
            except Exception:
                pass

            if db_path.exists():
                try:
                    os.chmod(db_path, 0o600)
                except Exception:
                    pass

            _init_tables(conn)
            _write_conn = conn
            _status = "fresh_after_corrupt" if was_corrupt else "ok"
        except (sqlite3.OperationalError, PermissionError, OSError) as e:
            LOG.warning("Failed to open %s for writing: %s; degrading", db_path, e)
            _status = "degraded"
            _write_conn = None
            return db_path

    # Merge or import state.json
    _sync_with_state_file()

    return db_path


def _raw_load_notify() -> dict | None:
    if _write_conn is None:
        return None
    try:
        cur = _write_conn.execute("SELECT value FROM notify WHERE key='data'")
        row = cur.fetchone()
        if row and row[0]:
            return json.loads(row[0])
    except Exception:
        pass
    return None


def _sync_with_state_file():
    """Sync between database and state.json mirror."""
    global _degraded_notify_cache
    if _status == "degraded" or _write_conn is None:
        return

    state_path = store.state.STATE_PATH
    state_notify = None
    if state_path.is_file():
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("auto_notify"), dict):
                state_notify = raw["auto_notify"]
        except Exception:
            state_notify = None

    with _lock:
        db_notify = _raw_load_notify()

        # If degraded cache exists, merge it into db
        if _degraded_notify_cache:
            db_notify = merge_notify(db_notify, _degraded_notify_cache)
            _degraded_notify_cache = None
            _save_notify_locked(db_notify)

        mirror_cur = _write_conn.execute("SELECT value FROM meta WHERE key='mirror'")
        mirror_row = mirror_cur.fetchone()
        mirror_hash = mirror_row[0] if mirror_row else None

        if state_notify is not None:
            state_hash = hash_auto_notify(state_notify)
            if mirror_hash != state_hash:
                # Hash mismatch -> merge
                merged = merge_notify(db_notify, state_notify)
                _save_notify_locked(merged)
            elif db_notify is None:
                _save_notify_locked(state_notify)
        elif db_notify is not None and _degraded_notify_cache:
            _save_notify_locked(db_notify)


def _try_reopen_locked() -> bool:
    """Attempt to reopen connection and recover from degraded state."""
    global _write_conn, _status
    if _current_db_path is None:
        return False
    db_path = _current_db_path
    if _write_conn is not None:
        # A connection left over from a failed commit is not reused: start again from a fresh one.
        try:
            _write_conn.close()
        except Exception:
            pass
        _write_conn = None
    try:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path), check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        try:
            conn.execute("PRAGMA fullfsync=1")
        except Exception:
            pass
        if db_path.exists():
            try:
                os.chmod(db_path, 0o600)
            except Exception:
                pass
        _init_tables(conn)
        _write_conn = conn
        _status = "ok"
        LOG.info("Recovered database %s from degraded mode", db_path)
        _sync_with_state_file()
        return True
    except (sqlite3.OperationalError, PermissionError, OSError):
        return False


def _save_notify_locked(data: dict):
    global _last_saved_notify_hash
    if _write_conn is None:
        return
    val = json.dumps(data, ensure_ascii=False)
    _write_conn.execute("INSERT OR REPLACE INTO notify (key, value) VALUES ('data', ?)", (val,))
    mirror_hash = hash_auto_notify(data)
    _write_conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('mirror', ?)", (mirror_hash,))
    _write_conn.commit()
    _last_saved_notify_hash = mirror_hash


def notify_load() -> dict:
    with _lock:
        if _status == "degraded" or _write_conn is None:
            if _degraded_notify_cache is not None:
                return dict(_degraded_notify_cache)
            # Try loading from state.json
            state_path = store.state.STATE_PATH
            if state_path.is_file():
                try:
                    raw = json.loads(state_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict) and isinstance(raw.get("auto_notify"), dict):
                        return raw["auto_notify"]
                except Exception:
                    pass
            return {}

        data = _raw_load_notify()
        if data is not None:
            return data
        return {}


def notify_save(data: dict):
    global _degraded_notify_cache, _status
    if not isinstance(data, dict):
        return
    current_hash = hash_auto_notify(data)
    with _lock:
        if _status == "degraded" or _write_conn is None:
            _degraded_notify_cache = dict(data)
            if not _try_reopen_locked():
                return
        # Every state with a write connection saves, fresh_after_corrupt included; only degraded keeps to memory.
        if _status != "degraded" and _write_conn is not None:
            if current_hash == _last_saved_notify_hash:
                return  # Skip write when content is unchanged
            try:
                _save_notify_locked(data)
            except (sqlite3.OperationalError, OSError) as e:
                LOG.warning("notify_save failed, switching to degraded: %s", e)
                _status = "degraded"
                _degraded_notify_cache = dict(data)


def note_mirror_hash(hash_val: str):
    """Remember the hash of the auto_notify key just written to state.json. No commit: callers may hold poller.lock."""
    global _pending_mirror_hash
    with _mirror_pending_lock:
        _pending_mirror_hash = hash_val


def _drop_pending_mirror():
    global _pending_mirror_hash
    with _mirror_pending_lock:
        _pending_mirror_hash = None


def flush_mirror():
    """Commit the noted state.json hash to meta.mirror. Call outside poller.lock.

    A degraded database keeps the hash noted for the next flush; a startup merge would catch up anyway."""
    global _pending_mirror_hash
    with _lock:
        with _mirror_pending_lock:
            hash_val = _pending_mirror_hash
        if hash_val is None or _status == "degraded" or _write_conn is None:
            return
        try:
            # Check the live row instead of caching in memory because _save_notify_locked also writes meta.mirror.
            row = _write_conn.execute("SELECT value FROM meta WHERE key='mirror'").fetchone()
            if row is None or row[0] != hash_val:
                _write_conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('mirror', ?)", (hash_val,))
                _write_conn.commit()
        except Exception as e:
            LOG.warning("meta.mirror commit failed: %s", e)
            try:
                _write_conn.rollback()
            except Exception:
                pass
            return
        with _mirror_pending_lock:
            if _pending_mirror_hash == hash_val:
                _pending_mirror_hash = None


def get_runs() -> list[dict]:
    with _lock:
        if _write_conn is None:
            return []
        try:
            cur = _write_conn.execute("SELECT value FROM meta WHERE key='runs'")
            row = cur.fetchone()
            if not row or not row[0]:
                return []
            text = row[0].strip()
            if not text:
                return []
            if text.startswith("["):
                return json.loads(text)
            runs = []
            for line in text.splitlines():
                line = line.strip()
                if line:
                    runs.append(json.loads(line))
            return runs
        except Exception:
            return []


def record_run(commit: str | None = None, start_time: float | None = None, outbox: bool = False):
    with _lock:
        if _status == "degraded" or _write_conn is None:
            return
        if commit is None:
            commit = get_git_commit()
        if start_time is None:
            start_time = time.time()
        entry = {
            "commit": commit,
            "start_time": start_time,
            "outbox": bool(outbox),
        }
        runs = []
        try:
            cur = _write_conn.execute("SELECT value FROM meta WHERE key='runs'")
            row = cur.fetchone()
            if row and row[0]:
                text = row[0].strip()
                if text.startswith("["):
                    runs = json.loads(text)
                else:
                    for line in text.splitlines():
                        line = line.strip()
                        if line:
                            runs.append(json.loads(line))
        except Exception:
            runs = []

        runs.append(entry)
        runs = runs[-RUNS_LIMIT:]
        val = "\n".join(json.dumps(r, ensure_ascii=False) for r in runs)
        _write_conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('runs', ?)", (val,))
        _write_conn.commit()


def backup_if_due(now: float | None = None):
    if now is None:
        now = time.time()
    with _lock:
        if _status == "degraded" or _write_conn is None or _current_db_path is None:
            return
        date_str = time.strftime("%Y%m%d", time.localtime(now))
        backup_path = _current_db_path.parent / f"{_current_db_path.name}.backup-{date_str}"
        if backup_path.exists():
            return
        try:
            dst_conn = sqlite3.connect(str(backup_path))
            _write_conn.backup(dst_conn)
            dst_conn.execute("PRAGMA journal_mode=DELETE")
            dst_conn.close()
        except Exception as e:
            LOG.warning("Failed to create backup at %s: %s", backup_path, e)
            return

    # Verify backup with PRAGMA quick_check
    accessible, is_ok = _check_db_integrity(backup_path)
    if not (accessible and is_ok):
        backup_path.unlink(missing_ok=True)
        LOG.warning("Backup failed quick_check, deleted: %s", backup_path)
        return

    # Prune older backups
    all_backups = sorted([p for p in _current_db_path.parent.glob(f"{_current_db_path.name}.backup-*") if not p.name.endswith(("-wal", "-shm"))])
    while len(all_backups) > KEEP_BACKUPS:
        oldest = all_backups.pop(0)
        oldest.unlink(missing_ok=True)


def close_db():
    global _write_conn, _current_db_path, _status, _degraded_notify_cache, _last_saved_notify_hash
    global _generation, _opened_lazily
    with _lock:
        _generation += 1
        _opened_lazily = False
        _mem_outbox.clear()
        _mem_lead_wake_state.clear()
        _mem_lead_wake_dedup.clear()
        _mem_handover_suppression.clear()
        if _write_conn is not None:
            try:
                _write_conn.close()
            except Exception:
                pass
            _write_conn = None
        _current_db_path = None
        _status = "ok"
        _degraded_notify_cache = None
        _last_saved_notify_hash = None
    _drop_pending_mirror()


# -- outbox (#872)

def generation() -> int:
    with _lock:
        return _generation


def is_open() -> bool:
    """Whether a database was opened (explicitly, or by a write that needed one). Reading code asks this first so it
    never creates board.db just by looking."""
    with _lock:
        return _current_db_path is not None


def ensure_open():
    """Open the database at the default path when nothing opened it yet (a test or tool that builds a Poller by hand).

    A database opened this way follows STATE_PATH: when that moves, it is opened again at the new place. One opened
    with an explicit open_db stays where it is."""
    global _opened_lazily
    with _lock:
        if _current_db_path is None or (_opened_lazily and _current_db_path != get_db_path()):
            open_db()
            _opened_lazily = True


def _outbox_ready_locked() -> bool:
    """True when the outbox rows are in SQLite; False when they are kept in memory (degraded)."""
    if _write_conn is not None and _status != "degraded":
        return True
    if _current_db_path is not None and _try_reopen_locked():
        return True
    return False


def _outbox_row(project, status, data):
    return (data["id"], project or "", status, json.dumps(data, ensure_ascii=False))


def outbox_insert(item: dict) -> bool:
    """Add one item. False when an item with that id exists already (the caller reads the existing one)."""
    ensure_open()
    with _lock:
        if _outbox_ready_locked():
            try:
                cur = _write_conn.execute(
                    "INSERT OR IGNORE INTO outbox (id, project, status, data) VALUES (?, ?, ?, ?)",
                    _outbox_row(item.get("project"), item["status"], item),
                )
                _write_conn.commit()
                return cur.rowcount == 1
            except (sqlite3.OperationalError, OSError) as e:
                LOG.warning("outbox write failed, keeping it in memory: %s", e)
        if item["id"] in _mem_outbox:
            return False
        _mem_outbox[item["id"]] = dict(item)
        return True


def outbox_get(item_id: str) -> dict | None:
    ensure_open()
    with _lock:
        if _outbox_ready_locked():
            try:
                row = _write_conn.execute("SELECT data FROM outbox WHERE id=?", (item_id,)).fetchone()
                if row:
                    return json.loads(row[0])
            except (sqlite3.OperationalError, OSError, ValueError):
                pass
        item = _mem_outbox.get(item_id)
        return dict(item) if item else None


def outbox_cas(item_id: str, expect, fields: dict) -> dict | None:
    """Merge fields into an item when its status is in expect (None: any). Returns the new item, or None when the item
    is missing or in another status. This is the only way an item changes, so two callers cannot both win."""
    ensure_open()
    with _lock:
        if _outbox_ready_locked():
            try:
                row = _write_conn.execute("SELECT status, data FROM outbox WHERE id=?", (item_id,)).fetchone()
                if row and (expect is None or row[0] in expect):
                    item = {**json.loads(row[1]), **fields}
                    _write_conn.execute(
                        "UPDATE outbox SET status=?, project=?, data=? WHERE id=?",
                        (item["status"], item.get("project") or "", json.dumps(item, ensure_ascii=False), item_id),
                    )
                    _write_conn.commit()
                    return item
                if row:
                    return None
            except (sqlite3.OperationalError, OSError, ValueError) as e:
                LOG.warning("outbox update failed, using memory: %s", e)
        item = _mem_outbox.get(item_id)
        if item is None or (expect is not None and item["status"] not in expect):
            return None
        item.update(fields)
        return dict(item)


def outbox_list(project: str | None = None, statuses=None) -> list[dict]:
    ensure_open()
    with _lock:
        rows = []
        if _outbox_ready_locked():
            try:
                query, args = "SELECT data FROM outbox", []
                where = []
                if project is not None:
                    where.append("project=?")
                    args.append(project)
                if statuses is not None:
                    statuses = list(statuses)
                    where.append("status IN (%s)" % ",".join("?" * len(statuses)))
                    args.extend(statuses)
                if where:
                    query += " WHERE " + " AND ".join(where)
                rows = [json.loads(r[0]) for r in _write_conn.execute(query + " ORDER BY rowid", args)]
            except (sqlite3.OperationalError, OSError, ValueError) as e:
                LOG.warning("outbox read failed: %s", e)
        mem = [
            dict(i) for i in _mem_outbox.values()
            if (project is None or i.get("project") == project) and (statuses is None or i["status"] in statuses)
        ]
        return rows + mem


def outbox_prune(keep_seconds: float, now: float):
    """Drop finished items older than keep_seconds (delivered, withdrawn, abandoned)."""
    ensure_open()
    with _lock:
        if not _outbox_ready_locked():
            return
        try:
            rows = _write_conn.execute(
                "SELECT id, data FROM outbox WHERE status IN ('delivered', 'withdrawn', 'abandoned')"
            ).fetchall()
            old = [r[0] for r in rows if now - float(json.loads(r[1]).get("status_ts") or now) > keep_seconds]
            for item_id in old:
                _write_conn.execute("DELETE FROM outbox WHERE id=?", (item_id,))
            if old:
                _write_conn.commit()
        except (sqlite3.OperationalError, OSError, ValueError) as e:
            LOG.warning("outbox prune failed: %s", e)


# -- lead_wake persistence & handover suppression (#247)

def _ro_query(sql: str, params: tuple = ()):
    """Read rows from an existing board.db without opening or creating a new database file."""
    db_path = get_db_path()
    if not db_path.is_file():
        return None
    try:
        conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return None


def _norm_project_key(project: str) -> str:
    return str(project or "").strip()


def begin_handover_suppression(
    project: str,
    ttl_seconds: float = DEFAULT_HANDOVER_TTL_SECONDS,
    *,
    reason: str = "",
    now: float | None = None,
) -> dict:
    """Suppress unexpected-exit wake-ups for `project` until `now + ttl_seconds`."""
    proj = _norm_project_key(project)
    if not proj:
        raise ValueError("project cannot be empty")
    if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, (int, float)) or ttl_seconds <= 0:
        raise ValueError(f"invalid ttl_seconds: {ttl_seconds!r}")
    ts = float(time.time() if now is None else now)
    until_ts = ts + float(ttl_seconds)
    record = {
        "project": proj,
        "started_at": ts,
        "until_ts": until_ts,
        "reason": str(reason or ""),
    }
    ensure_open()
    with _lock:
        if _outbox_ready_locked():
            try:
                _write_conn.execute(
                    "INSERT OR REPLACE INTO handover_suppression "
                    "(project, until_ts, reason, started_at) VALUES (?, ?, ?, ?)",
                    (proj, until_ts, record["reason"], ts),
                )
                _write_conn.commit()
                _mem_handover_suppression.pop(proj, None)
                return record
            except (sqlite3.OperationalError, OSError) as e:
                LOG.warning("handover_suppression write failed, keeping in memory: %s", e)
        _mem_handover_suppression[proj] = record
        return dict(record)


def end_handover_suppression(project: str) -> bool:
    """Clear active handover suppression for `project`; returns True if a record was removed."""
    proj = _norm_project_key(project)
    if not proj:
        return False
    removed = False
    with _lock:
        if proj in _mem_handover_suppression:
            _mem_handover_suppression.pop(proj, None)
            removed = True
        if not is_open() and not get_db_path().is_file():
            return removed
        ensure_open()
        if _outbox_ready_locked():
            try:
                cur = _write_conn.execute(
                    "DELETE FROM handover_suppression WHERE project=?",
                    (proj,),
                )
                _write_conn.commit()
                if cur.rowcount:
                    removed = True
            except (sqlite3.OperationalError, OSError) as e:
                LOG.warning("handover_suppression delete failed: %s", e)
    return removed


def is_handover_suppressed(project: str, *, now: float | None = None) -> bool:
    """True when `project` has an active, unexpired handover suppression window."""
    proj = _norm_project_key(project)
    if not proj:
        return False
    ts = float(time.time() if now is None else now)
    with _lock:
        mem = _mem_handover_suppression.get(proj)
        if mem is not None:
            if ts < float(mem["until_ts"]):
                return True
            _mem_handover_suppression.pop(proj, None)
            return False
        if _outbox_ready_locked():
            try:
                row = _write_conn.execute(
                    "SELECT until_ts FROM handover_suppression WHERE project=?",
                    (proj,),
                ).fetchone()
                if not row:
                    return False
                if ts < float(row[0]):
                    return True
                _write_conn.execute("DELETE FROM handover_suppression WHERE project=?", (proj,))
                _write_conn.commit()
                return False
            except (sqlite3.OperationalError, OSError, ValueError):
                return False
        rows = _ro_query("SELECT until_ts FROM handover_suppression WHERE project=?", (proj,))
        if rows:
            return ts < float(rows[0][0])
        return False


def lead_wake_record(
    dedup_key: str,
    *,
    project: str = "",
    kind: str = "",
    woken_at: float | None = None,
    meta: dict | None = None,
) -> dict:
    """Persist a lead wake entry in the deduplication ledger."""
    key = str(dedup_key or "").strip()
    if not key:
        raise ValueError("dedup_key cannot be empty")
    ts = float(time.time() if woken_at is None else woken_at)
    meta_dict = dict(meta) if isinstance(meta, dict) else {}
    entry = {
        "dedup_key": key,
        "project": str(project or ""),
        "kind": str(kind or ""),
        "woken_at": ts,
        "meta": meta_dict,
    }
    meta_json = json.dumps(meta_dict, ensure_ascii=False)
    ensure_open()
    with _lock:
        if _outbox_ready_locked():
            try:
                _write_conn.execute(
                    "INSERT OR REPLACE INTO lead_wake_dedup "
                    "(dedup_key, project, kind, woken_at, meta) VALUES (?, ?, ?, ?, ?)",
                    (key, entry["project"], entry["kind"], ts, meta_json),
                )
                count_row = _write_conn.execute("SELECT COUNT(*) FROM lead_wake_dedup").fetchone()
                total = int(count_row[0]) if count_row else 0
                if total > KEEP_LEAD_WAKE_DEDUP:
                    excess = total - KEEP_LEAD_WAKE_DEDUP
                    _write_conn.execute(
                        "DELETE FROM lead_wake_dedup WHERE dedup_key IN ("
                        "SELECT dedup_key FROM lead_wake_dedup ORDER BY woken_at ASC LIMIT ?)",
                        (excess,),
                    )
                _write_conn.commit()
                _mem_lead_wake_dedup.pop(key, None)
                return entry
            except (sqlite3.OperationalError, OSError) as e:
                LOG.warning("lead_wake_record failed, keeping in memory: %s", e)
        _mem_lead_wake_dedup[key] = entry
        if len(_mem_lead_wake_dedup) > KEEP_LEAD_WAKE_DEDUP:
            oldest = sorted(_mem_lead_wake_dedup, key=lambda k: _mem_lead_wake_dedup[k]["woken_at"])
            for old_key in oldest[: len(_mem_lead_wake_dedup) - KEEP_LEAD_WAKE_DEDUP]:
                _mem_lead_wake_dedup.pop(old_key, None)
        return dict(entry)


def lead_wake_get(dedup_key: str) -> dict | None:
    """Read one deduplication ledger entry without creating board.db if unopened."""
    key = str(dedup_key or "").strip()
    if not key:
        return None
    with _lock:
        if key in _mem_lead_wake_dedup:
            return dict(_mem_lead_wake_dedup[key])
        if _outbox_ready_locked():
            try:
                row = _write_conn.execute(
                    "SELECT dedup_key, project, kind, woken_at, meta FROM lead_wake_dedup WHERE dedup_key=?",
                    (key,),
                ).fetchone()
                if row:
                    return {
                        "dedup_key": row[0],
                        "project": row[1],
                        "kind": row[2],
                        "woken_at": float(row[3]),
                        "meta": json.loads(row[4]) if row[4] else {},
                    }
            except (sqlite3.OperationalError, OSError, ValueError):
                return None
            return None
        rows = _ro_query(
            "SELECT dedup_key, project, kind, woken_at, meta FROM lead_wake_dedup WHERE dedup_key=?",
            (key,),
        )
        if rows:
            row = rows[0]
            try:
                parsed_meta = json.loads(row[4]) if row[4] else {}
            except ValueError:
                parsed_meta = {}
            return {
                "dedup_key": row[0],
                "project": row[1],
                "kind": row[2],
                "woken_at": float(row[3]),
                "meta": parsed_meta,
            }
        return None


def lead_wake_was_woken(
    dedup_key: str,
    *,
    within_seconds: float | None = None,
    now: float | None = None,
) -> bool:
    """True when `dedup_key` was woken (optionally within `within_seconds` of `now`)."""
    entry = lead_wake_get(dedup_key)
    if entry is None:
        return False
    if within_seconds is None:
        return True
    ts = float(time.time() if now is None else now)
    return 0.0 <= (ts - float(entry["woken_at"])) < float(within_seconds)


def lead_wake_recent(
    project: str,
    *,
    kinds: tuple[str, ...] | list[str] | None = None,
    within_seconds: float | None = None,
    now: float | None = None,
) -> list[dict]:
    """List recent lead_wake_dedup entries for one project without creating board.db if unopened."""
    proj = str(project or "").strip()
    if not proj:
        return []
    ts = float(time.time() if now is None else now)
    kind_set = set(kinds) if kinds else None
    by_key: dict[str, dict] = {}
    with _lock:
        if _outbox_ready_locked():
            try:
                rows = _write_conn.execute(
                    "SELECT dedup_key, project, kind, woken_at, meta FROM lead_wake_dedup WHERE project=?",
                    (proj,),
                ).fetchall()
            except (sqlite3.OperationalError, OSError):
                rows = []
            for r in rows:
                try:
                    parsed_meta = json.loads(r[4]) if r[4] else {}
                except ValueError:
                    parsed_meta = {}
                by_key[r[0]] = {
                    "dedup_key": r[0],
                    "project": r[1],
                    "kind": r[2],
                    "woken_at": float(r[3]),
                    "meta": parsed_meta,
                }
        else:
            for r in _ro_query(
                "SELECT dedup_key, project, kind, woken_at, meta FROM lead_wake_dedup WHERE project=?",
                (proj,),
            ) or ():
                try:
                    parsed_meta = json.loads(r[4]) if r[4] else {}
                except ValueError:
                    parsed_meta = {}
                by_key[r[0]] = {
                    "dedup_key": r[0],
                    "project": r[1],
                    "kind": r[2],
                    "woken_at": float(r[3]),
                    "meta": parsed_meta,
                }
        for key, entry in _mem_lead_wake_dedup.items():
            if entry.get("project") == proj:
                by_key[key] = dict(entry)
    results: list[dict] = []
    for entry in by_key.values():
        if kind_set is not None and entry.get("kind") not in kind_set:
            continue
        if within_seconds is not None:
            age = ts - float(entry.get("woken_at") or 0.0)
            if age < 0.0 or age >= float(within_seconds):
                continue
        results.append(entry)
    return results


def lead_wake_state_get(key: str, default=None):
    """Read a persisted JSON state value for lead_wake without creating board.db."""
    name = str(key or "").strip()
    if not name:
        return default
    with _lock:
        if name in _mem_lead_wake_state:
            return _mem_lead_wake_state[name][0]
        if _outbox_ready_locked():
            try:
                row = _write_conn.execute(
                    "SELECT value FROM lead_wake_state WHERE key=?",
                    (name,),
                ).fetchone()
                if row:
                    return json.loads(row[0])
            except (sqlite3.OperationalError, OSError, ValueError):
                return default
            return default
        rows = _ro_query("SELECT value FROM lead_wake_state WHERE key=?", (name,))
        if rows:
            try:
                return json.loads(rows[0][0])
            except ValueError:
                return default
        return default


def lead_wake_state_set(key: str, value, *, now: float | None = None) -> None:
    """Persist a JSON state value for lead_wake."""
    name = str(key or "").strip()
    if not name:
        raise ValueError("key cannot be empty")
    ts = float(time.time() if now is None else now)
    encoded = json.dumps(value, ensure_ascii=False)
    ensure_open()
    with _lock:
        if _outbox_ready_locked():
            try:
                _write_conn.execute(
                    "INSERT OR REPLACE INTO lead_wake_state (key, value, updated_at) VALUES (?, ?, ?)",
                    (name, encoded, ts),
                )
                _write_conn.commit()
                _mem_lead_wake_state.pop(name, None)
                return
            except (sqlite3.OperationalError, OSError) as e:
                LOG.warning("lead_wake_state_set failed, keeping in memory: %s", e)
        _mem_lead_wake_state[name] = (json.loads(encoded), ts)


def lead_wake_state_delete(key: str) -> bool:
    """Delete a persisted lead_wake state key."""
    name = str(key or "").strip()
    if not name:
        return False
    removed = False
    with _lock:
        if name in _mem_lead_wake_state:
            _mem_lead_wake_state.pop(name, None)
            removed = True
        if not is_open() and not get_db_path().is_file():
            return removed
        ensure_open()
        if _outbox_ready_locked():
            try:
                cur = _write_conn.execute("DELETE FROM lead_wake_state WHERE key=?", (name,))
                _write_conn.commit()
                if cur.rowcount:
                    removed = True
            except (sqlite3.OperationalError, OSError) as e:
                LOG.warning("lead_wake_state_delete failed: %s", e)
    return removed


def lead_wake_heartbeat_info() -> dict | None:
    """Return the last persisted lead-wake heartbeat dict, or None."""
    data = lead_wake_state_get("heartbeat")
    if isinstance(data, dict):
        at = data.get("at")
        if isinstance(at, (int, float)) and not isinstance(at, bool):
            return dict(data)
    return None


def lead_wake_heartbeat_get() -> float | None:
    """Return the last persisted lead-wake heartbeat epoch seconds, or None."""
    info = lead_wake_heartbeat_info()
    return float(info["at"]) if info is not None else None


def lead_wake_heartbeat_set(now: float | None = None, *, projects: list[str] | tuple[str, ...] | set[str] | None = None) -> float:
    """Persist the current lead-wake liveness heartbeat timestamp (and optional watched projects)."""
    ts = float(time.time() if now is None else now)
    payload: dict = {"at": ts, "pid": os.getpid()}
    if projects is not None:
        payload["projects"] = sorted({str(p) for p in projects if p})
    lead_wake_state_set("heartbeat", payload, now=ts)
    return ts


def lead_wake_takeover_get() -> dict:
    """Return persisted single-backend takeover flags {target_key: bool}."""
    data = lead_wake_state_get("takeover")
    if not isinstance(data, dict):
        return {}
    return {
        str(k): bool(v)
        for k, v in data.items()
        if isinstance(k, str) and k and isinstance(v, bool)
    }


def lead_wake_takeover_set(target: str, enabled: bool, *, now: float | None = None) -> dict:
    """Persist single-backend takeover flag for a project/coord target (or '*' for all)."""
    key = str(target or "").strip()
    if not key:
        raise ValueError("target cannot be empty")
    current = lead_wake_takeover_get()
    current[key] = bool(enabled)
    lead_wake_state_set("takeover", current, now=now)
    return current


atexit.register(close_db)
