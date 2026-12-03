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


atexit.register(close_db)
