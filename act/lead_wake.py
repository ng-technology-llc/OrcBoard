"""Single-backend lead waking, watchdog guard passes, and outage catch-up (#247)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
import json
import logging
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
from typing import Any

from act import outbox, owner_nudge, web_push_runner
import collect.relays
import common.beats
from common import lead_paths
from common.names import is_lead_name
import domain.lead_wake
from orc.base import github, projects, screen, terminal
from orc.base.terminal import TerminalError
import readonly
import store.db

LOG = logging.getLogger("server")

THREAD_NAME = "lead-wake"
DEFAULT_INTERVAL_SECONDS = 15.0
EVENTS_TIMEOUT_SECONDS = 60.0
EVENTS_RETRY_DELAY_SECONDS = 2.0
SUBPROCESS_TIMEOUT_SECONDS = 60.0
LOG_READ_BYTES = 8192

COORD_REL_DIRS = (Path(".claude") / "coord", Path(".scratch") / "coord")
WATCH_LOCK_NAME = "watch.lock"
WATCH_JSON_NAME = "watch.json"
DISPATCH_FILE_NAME = "dispatch.json"
RELAY_FILE_RE = re.compile(r"relay-(\d+)\.json")
GITHUB_SLUG_RE = re.compile(r"github\.com[:/]([^/\s]+/[^/\s]+?)(?:\.git)?/?$")
QUEUE_LINE_RE = re.compile(r"running=(\d+)[^\n]*?cores=([0-9.]+)/")
MEM_PRESSURE_RE = domain.lead_wake.parse_memory_pressure
_WATCH_CMD_RE = re.compile(r"(?:^|[\s/\"'])watch\.py(?=$|[\s\"'])")
_WATCH_SEEN_KEYS = ("seen_wakes", "seen_merged", "seen_red")


# -- public handover suppression (#248) --------------------------------------

def begin_handover_suppression(
    project: str,
    ttl_seconds: float = domain.lead_wake.DEFAULT_HANDOVER_TTL_SECONDS,
    *,
    reason: str = "",
    now: float | None = None,
) -> dict:
    """Suppress unexpected-exit wakes for `project` during handover until ended or TTL expires."""
    return store.db.begin_handover_suppression(project, ttl_seconds, reason=reason, now=now)


def end_handover_suppression(project: str) -> bool:
    """Lift handover wake suppression for `project`."""
    return store.db.end_handover_suppression(project)


def is_handover_suppressed(project: str, *, now: float | None = None) -> bool:
    """Return True if handover wake suppression is active (not expired) for `project`."""
    return store.db.is_handover_suppressed(project, now=now)


# -- public wake ledger & delivery (#250 + internal signals) ------------------

def was_woken(
    dedup_key: str,
    *,
    within_seconds: float | None = None,
    now: float | None = None,
    project: str | None = None,
    issue: int | None = None,
    kinds: Sequence[str] | None = None,
) -> bool:
    """Check whether `dedup_key` (or a recent wake for `(project, issue)`) was already recorded."""
    if dedup_key and store.db.lead_wake_was_woken(dedup_key, within_seconds=within_seconds, now=now):
        return True
    if project and issue is not None:
        recent = store.db.lead_wake_recent(project, kinds=kinds, within_seconds=within_seconds, now=now)
        for entry in recent:
            meta = entry.get("meta") if isinstance(entry.get("meta"), Mapping) else {}
            if meta.get("issue") == issue:
                return True
    return False


def get_wake_record(dedup_key: str) -> dict | None:
    """Return stored wake ledger record for `dedup_key`, or None."""
    return store.db.lead_wake_get(dedup_key)


def send_lead_wake(
    project: str,
    pane: str,
    text: str,
    *,
    dedup_key: str | None = None,
    kind: str = "lead_wake",
    source: str = "lead_wake",
    issue: int | None = None,
    meta: Mapping[str, Any] | None = None,
    within_seconds: float | None = None,
    force: bool = False,
    poller=None,
    reader=None,
    now: float | None = None,
    send_now_fn=None,
) -> dict | None:
    """Send an urgent lead wake immediately via outbox.send_now and record its dedup ledger entry.

    Raises TerminalError(..., kind="readonly") if readonly.ENABLED is set.
    Returns None when suppressed by dedup_key (unless `force=True`) or when delivery
    is not confirmed as `"delivered"`.
    """
    if getattr(readonly, "ENABLED", False):
        raise TerminalError("只读实例不发送领队唤醒", kind="readonly")
    ts = float(time.time() if now is None else now)
    if not force and project and is_handover_suppressed(str(project), now=ts):
        return None
    if dedup_key and not force:
        if was_woken(dedup_key, within_seconds=within_seconds, now=ts):
            return None
    target_pane = str(pane or "").strip()
    if not target_pane:
        raise ValueError("pane is required for send_lead_wake")
    formatted = domain.lead_wake.ensure_auto_prefix(text)
    if not formatted:
        raise ValueError("wake text must not be empty")

    sender = send_now_fn or outbox.send_now
    item = sender(
        {
            "project": str(project or ""),
            "pane": target_pane,
            "kind": "lead_wake",
            "text": formatted,
            "source": str(source or "lead_wake"),
        },
        now=ts,
        poller=poller,
        reader=reader,
    )
    if not isinstance(item, Mapping) or item.get("status") != "delivered":
        return None
    if dedup_key:
        record_meta = dict(meta) if isinstance(meta, Mapping) else {}
        if issue is not None and "issue" not in record_meta:
            record_meta["issue"] = issue
        if item.get("id"):
            record_meta.setdefault("outbox_id", item["id"])
        store.db.lead_wake_record(
            dedup_key,
            project=str(project or ""),
            kind=str(kind or "lead_wake"),
            woken_at=ts,
            meta=record_meta,
        )
    return item


# -- takeover switch & watch.lock detection -----------------------------------

def _read_json_dict(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_coord_takeover_flag(coord_dirs: Iterable[Path | str]) -> bool | None:
    for raw_dir in coord_dirs:
        if not raw_dir:
            continue
        cdir = Path(raw_dir)
        cfg = _read_json_dict(cdir / "lead-wake.json")
        if isinstance(cfg.get("enabled"), bool):
            return bool(cfg["enabled"])
        marker = cdir / "single-backend"
        if marker.is_file():
            try:
                text = marker.read_text(encoding="utf-8").strip().lower()
            except OSError:
                continue
            if text in ("", "1", "true", "on", "yes"):
                return True
            if text in ("0", "false", "off", "no"):
                return False
            try:
                parsed = json.loads(text)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict) and isinstance(parsed.get("enabled"), bool):
                return bool(parsed["enabled"])
    return None


def is_takeover_enabled(
    project_keys: Sequence[str],
    coord_dirs: Iterable[Path | str] = (),
    *,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Resolve whether single-backend lead-wake takeover is active for a project."""
    env_map = env if env is not None else os.environ
    env_val = env_map.get("ORCBOARD_LEAD_WAKE")
    coord_flag = _read_coord_takeover_flag(coord_dirs)
    db_flags = store.db.lead_wake_takeover_get()
    return domain.lead_wake.resolve_takeover_enabled(
        project_keys,
        db_flags=db_flags,
        coord_flag=coord_flag,
        env_value=env_val,
    )


def set_takeover_enabled(target: str, enabled: bool, *, now: float | None = None) -> dict:
    """Persist per-project (or '*') single-backend takeover switch in SQLite."""
    return store.db.lead_wake_takeover_set(target, enabled, now=now)


def _pid_runs_watch(pid: int) -> bool:
    """Verify via /proc/<pid>/cmdline or ps that a live PID is actually running watch.py."""
    proc_cmdline = Path(f"/proc/{pid}/cmdline")
    try:
        raw = proc_cmdline.read_bytes()
    except OSError:
        raw = b""
    if raw:
        cmdline = raw.replace(b"\x00", b" ").decode("utf-8", errors="replace")
        return bool(_WATCH_CMD_RE.search(cmdline))
    code, out, _ = _default_run_cmd(["ps", "-p", str(pid), "-o", "command="])
    if code == 0 and out:
        return bool(_WATCH_CMD_RE.search(out))
    return False


def is_legacy_watch_active(
    coord_dirs: Path | str | Iterable[Path | str] | None,
    *,
    pid_alive_fn=None,
) -> bool:
    """True when an active per-project `watch.py` owns `<coord_dir>/watch.lock`."""
    if coord_dirs is None:
        return False
    dirs = [coord_dirs] if isinstance(coord_dirs, (Path, str)) else list(coord_dirs)
    use_default_probe = pid_alive_fn is None or pid_alive_fn is collect.relays.alive
    alive_check = collect.relays.alive if use_default_probe else pid_alive_fn
    self_pid = os.getpid()
    for raw_dir in dirs:
        if not raw_dir:
            continue
        lock_path = Path(raw_dir) / WATCH_LOCK_NAME
        try:
            text = lock_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if not text.isdigit():
            continue
        pid = int(text)
        if pid <= 0 or pid == self_pid:
            continue
        try:
            if not alive_check(pid):
                continue
            if use_default_probe and not _pid_runs_watch(pid):
                continue
            return True
        except Exception:
            continue
    return False


# -- outage catch-up phone push ----------------------------------------------

def notify_outage_catchup(
    gap_seconds: float,
    caught_up_count: int,
    *,
    send_ntfy_fn=None,
    send_push_fn=None,
    ntfy_title: str | None = None,
    ntfy_body: str | None = None,
) -> dict[str, Any]:
    """Send a single live-gated urgent ntfy + Web Push alert for a >5min restart catch-up."""
    default_title, default_body = domain.lead_wake.format_outage_push_message(gap_seconds, caught_up_count)
    title = ntfy_title if ntfy_title is not None else default_title
    body = ntfy_body if ntfy_body is not None else default_body
    ntfy_sender = send_ntfy_fn or owner_nudge.send_urgent_ntfy
    push_sender = send_push_fn or web_push_runner.send_urgent_push

    ntfy_ok = False
    push_res: dict[str, Any] = {"sent": 0, "total": 0, "removed": 0, "skipped": "error"}
    try:
        ntfy_ok = bool(ntfy_sender(title, body))
    except Exception as exc:
        LOG.warning("lead-wake: 停机补齐 ntfy 推送出错（%s）", type(exc).__name__)
    try:
        res = push_sender(title, body)
        if isinstance(res, dict):
            push_res = res
    except Exception as exc:
        LOG.warning("lead-wake: 停机补齐网页推送出错（%s）", type(exc).__name__)
    return {"ntfy": ntfy_ok, "web_push": push_res, "title": title, "body": body}


# -- local OS & file helpers for migrated passes -----------------------------

def _default_run_cmd(argv: Sequence[str], *, cwd: str | None = None, timeout: float = SUBPROCESS_TIMEOUT_SECONDS) -> tuple[int, str, str]:
    try:
        res = subprocess.run(
            list(argv),
            cwd=cwd,
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )
        return res.returncode, res.stdout or "", res.stderr or ""
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout if isinstance(exc.stdout, str) else ""
        return 124, out, f"timed out after {timeout}s"
    except OSError as exc:
        return 127, "", str(exc)


def _read_log_tail(path: Path, size: int = LOG_READ_BYTES) -> str:
    try:
        with path.open("rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - size))
            return f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _default_load_reader(run_cmd_fn, checkq_script_fn, checkout: Path | None):
    def _load():
        try:
            one, five, _fifteen = os.getloadavg()
            return one, five
        except OSError:
            return None

    def _free_pct():
        if sys.platform == "darwin":
            code, out, _ = run_cmd_fn(["memory_pressure", "-Q"])
            return domain.lead_wake.parse_memory_pressure(out) if code == 0 else None
        try:
            return domain.lead_wake.parse_meminfo(Path("/proc/meminfo").read_text(encoding="utf-8"))
        except OSError:
            return None

    def _queue():
        script = checkq_script_fn(checkout) if callable(checkq_script_fn) else None
        if not script or not Path(script).is_file():
            return None
        code, out, _ = run_cmd_fn([sys.executable, str(script), "status"], cwd=str(checkout) if checkout else None)
        if code != 0:
            return None
        m = QUEUE_LINE_RE.search(out or "")
        return (int(m.group(1)), float(m.group(2))) if m else None

    def _top():
        code, out, _ = run_cmd_fn(["ps", "-Ao", "pid,pcpu,comm"])
        if code != 0:
            return None
        rows = []
        for line in (out or "").splitlines():
            parts = line.split(None, 2)
            if len(parts) < 3:
                continue
            try:
                cpu = float(parts[1])
            except ValueError:
                continue
            rows.append((cpu, parts[0], os.path.basename(parts[2].strip())))
        rows.sort(key=lambda r: -r[0])
        return [f"pid {pid} {cpu:.1f}% {name}" for cpu, pid, name in rows[:5]]

    return _load(), _free_pct(), _queue, _top


def _is_self_installed_lead(user_home: Path | None, checkout: Path, run_cmd_fn=None) -> bool:
    runner = run_cmd_fn or _default_run_cmd
    for root in lead_paths.installed_skill_roots(home=user_home):
        marker = root / "lead" / ".ng-managed.json"
        if not marker.is_file():
            continue
        data = _read_json_dict(marker)
        if data.get("managed_by") != "orcboard":
            continue
        if (checkout / "orc" / "entry" / "skills.py").is_file():
            return True
        commit = str(data.get("project_commit") or "").strip()
        if domain.lead_wake.COMMIT_PATTERN.fullmatch(commit):
            code, _, _ = runner(["git", "-C", str(checkout), "cat-file", "-e", f"{commit}^{{commit}}"])
            if code == 0:
                return True
    return False


def _repo_in_sources(sources: Mapping[str, Any], checkout: Path) -> bool:
    if not isinstance(sources, Mapping):
        return False
    here = os.path.realpath(checkout)
    for entry in sources.values():
        local = entry.get("local") if isinstance(entry, Mapping) else None
        if isinstance(local, str) and local and os.path.realpath(local) == here:
            return True
    return False


def _matches_checkout_fn(checkout: Path):
    here = os.path.realpath(checkout)

    def _check(local: str) -> bool:
        try:
            return os.path.realpath(local) == here
        except OSError:
            return False

    return _check


# -- project discovery & event normalization ---------------------------------

def _coord_dirs_for(checkout: Path) -> list[Path]:
    found: list[Path] = []
    primary = projects.coord_dir_for(checkout)
    if primary is not None:
        found.append(primary)
    for rel in COORD_REL_DIRS:
        candidate = checkout / rel
        if all(os.path.realpath(candidate) != os.path.realpath(p) for p in found):
            if candidate.is_dir():
                found.append(candidate)
    if not found:
        found.append(checkout / ".scratch" / "coord")
    return found


def _pick_coord_dir(checkout: Path) -> Path:
    candidates = _coord_dirs_for(checkout)
    for cdir in candidates:
        if (
            (cdir / WATCH_LOCK_NAME).is_file()
            or (cdir / WATCH_JSON_NAME).is_file()
            or any(cdir.glob("relay-*.json"))
            or (cdir / "seat.json").is_file()
        ):
            return cdir
    return candidates[0]


def _import_watch_cursor(coord_dirs: Iterable[Path | str]) -> dict[str, Any] | None:
    """Build an initial Signal 3 cursor from legacy `watch.json` if any `seen_*` key exists."""
    for raw_dir in coord_dirs:
        if not raw_dir:
            continue
        watch_path = Path(raw_dir) / WATCH_JSON_NAME
        if not watch_path.is_file():
            continue
        data = _read_json_dict(watch_path)
        if not any(key in data for key in _WATCH_SEEN_KEYS):
            continue
        cursor: dict[str, Any] = {
            key: dict(data[key]) if isinstance(data.get(key), Mapping) else {}
            for key in _WATCH_SEEN_KEYS
        }
        cursor["red_epochs"] = {}
        return cursor
    return None


def _build_pane_statuses(
    snap: Mapping[str, Any] | None,
    events: Sequence[Mapping[str, Any]] = (),
) -> dict[str, str]:
    """Build `{pane_id: status}` from snapshot panes/agents overlaid with round events."""
    statuses: dict[str, str] = {}
    if isinstance(snap, Mapping):
        for group_key in ("panes", "agents"):
            for entry in snap.get(group_key) or ():
                if not isinstance(entry, Mapping):
                    continue
                pane_id = str(entry.get("pane_id") or entry.get("ref") or "").strip()
                if not pane_id:
                    continue
                st = str(entry.get("agent_status") or entry.get("status") or "").strip().lower()
                if st and (st != "unknown" or pane_id not in statuses):
                    statuses[pane_id] = st
    for ev in events:
        if not isinstance(ev, Mapping):
            continue
        ref = str(ev.get("ref") or "").strip()
        if not ref:
            continue
        ev_type = str(ev.get("type") or "").strip().lower()
        ev_status = str(ev.get("status") or "").strip().lower()
        ev_state = str(ev.get("state") or "").strip().lower()
        if ev_type == "blocked" or ev_status == "blocked":
            statuses[ref] = "blocked"
        elif ev_type in ("exit", "removed", "lost") or ev_state in ("finished", "removed"):
            statuses[ref] = ev_state or ev_type
        elif ev_status:
            statuses[ref] = ev_status
        elif ev_type == "error":
            statuses[ref] = "error"
    return statuses


def _normalize_event(ev: Any) -> dict[str, Any]:
    if isinstance(ev, Mapping):
        return dict(ev)
    labels = getattr(ev, "labels", None)
    return {
        "type": getattr(ev, "type", ""),
        "ref": getattr(ev, "ref", ""),
        "backend": getattr(ev, "backend", ""),
        "project": getattr(ev, "project", "") or getattr(ev, "place", ""),
        "place": getattr(ev, "place", "") or getattr(ev, "project", ""),
        "name": getattr(ev, "name", ""),
        "status": getattr(ev, "status", None),
        "state": getattr(ev, "state", None),
        "turn": getattr(ev, "turn", None),
        "exit_code": getattr(ev, "exit_code", None),
        "reason": getattr(ev, "reason", None),
        "labels": dict(labels) if isinstance(labels, Mapping) else {},
        "changed_at": getattr(ev, "changed_at", None),
    }


def _pane_world(agent: Mapping[str, Any]) -> str:
    ref = str(agent.get("pane_id") or "")
    backend = str(agent.get("backend") or "").lower()
    if backend:
        return backend
    if ref.startswith("t-"):
        return "hc"
    return "herdr"


def _lead_pane_for(agents: Sequence[Mapping[str, Any]]) -> str | None:
    leads = [ag for ag in agents if is_lead_name(ag.get("name") or ag.get("label"))]
    if not leads:
        return None
    for ag in leads:
        if ag.get("pane_id"):
            return str(ag["pane_id"])
    return None


def _read_relay_states(coord_dir: Path) -> tuple[dict[int, dict[str, Any]], dict[int, str]]:
    states: dict[int, dict[str, Any]] = {}
    logs: dict[int, str] = {}
    if not coord_dir.is_dir():
        return states, logs
    for path in sorted(coord_dir.glob("relay-*.json")):
        m = RELAY_FILE_RE.fullmatch(path.name)
        if not m:
            continue
        iss = int(m.group(1))
        data = _read_json_dict(path)
        if not data:
            continue
        states[iss] = data
        log_path = coord_dir / f"relay-{iss}.log"
        if log_path.is_file():
            logs[iss] = _read_log_tail(log_path)
    return states, logs


def _read_red_markers(coord_dir: Path) -> dict[str, str]:
    markers: dict[str, str] = {}
    if not coord_dir.is_dir():
        return markers
    names = list(domain.lead_wake.RED_MARKER_NAMES)
    for path in sorted(coord_dir.glob(f"*{domain.lead_wake.CI_RED_SUFFIX}")):
        if path.is_file() and path.name not in names:
            names.append(path.name)
    for name in names:
        p = coord_dir / name
        if p.is_file():
            try:
                markers[name] = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
    return markers


def _resolve_privacy_scan_script(checkout: Path | None) -> Path | None:
    for base in (checkout, lead_paths.default_repo_dir()):
        if base is None:
            continue
        res = lead_paths.resolve_builtin_skill("lead", Path("scripts") / "privacy_scan.py", repo_dir=base)
        if res.found and res.path is not None and res.path.is_file():
            return res.path
    return None


def _load_privacy_settings(coord_dirs: Iterable[Path | str]) -> tuple[bool, float | None, bool]:
    """Return `(scan_privacy, privacy_since_ts, setting_error)` from dispatch.json."""
    for raw_dir in coord_dirs:
        if not raw_dir:
            continue
        path = Path(raw_dir) / DISPATCH_FILE_NAME
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return True, None, True
        if not isinstance(data, dict):
            return True, None, True
        privacy = data.get("privacy", "off")
        if privacy not in ("off", "required"):
            return True, None, True
        if privacy == "off":
            return False, None, False
        raw_since = data.get("privacy_since")
        if raw_since is None:
            return True, None, False
        if not isinstance(raw_since, str):
            return True, None, True
        since_ts = domain.lead_wake.parse_timestamp(raw_since)
        if since_ts is None:
            return True, None, True
        return True, since_ts, False
    return False, None, False


def _comparable_agent_entry(ag: Mapping[str, Any]) -> dict[str, Any]:
    """Persist minimal comparable snapshot fields for cross-restart Signal 1 reconciliation."""
    labels = ag.get("labels") if isinstance(ag.get("labels"), Mapping) else {}
    return {
        "pane_id": ag.get("pane_id") or "",
        "name": ag.get("name") or ag.get("label") or "",
        "agent_status": ag.get("agent_status") or ag.get("status") or "",
        "turn": ag.get("turn") if ag.get("turn") is not None else ag.get("completion_seq"),
        "completion_seq": ag.get("completion_seq"),
        "backend": ag.get("backend") or "",
        "labels": dict(labels),
    }


def _checkout_for_item(item: Mapping[str, Any]) -> Path | None:
    """Resolve main checkout path from real snapshot fields (`foreground_cwd`, `cwd`, `path`)."""
    candidates = [
        str(raw or "").strip()
        for raw in (item.get("foreground_cwd"), item.get("cwd"), item.get("path"))
        if str(raw or "").strip()
    ]
    for raw in candidates:
        p = Path(raw)
        resolved = projects.find_main_checkout(p) or projects.find_repo(p)
        if resolved is not None:
            return resolved
    for raw in candidates:
        p = Path(raw)
        if any((p / rel).is_dir() for rel in COORD_REL_DIRS):
            return p
    return None


def _item_matches_checkout(item: Mapping[str, Any], checkout: Path, known_ws: Iterable[str]) -> bool:
    item_checkout = _checkout_for_item(item)
    if item_checkout is not None and os.path.realpath(item_checkout) == os.path.realpath(checkout):
        return True
    ws_vals = {
        str(item.get("workspace") or "").strip(),
        str(item.get("workspace_id") or "").strip(),
    } - {""}
    return bool(ws_vals & set(known_ws))


def _serialize_project_ctx(proj: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "project_key": str(proj["project_key"]),
        "checkout": str(proj["checkout"]),
        "coord_dir": str(proj["coord_dir"]),
        "coord_dirs": [str(p) for p in proj.get("coord_dirs") or ()],
        "prefix": str(proj["prefix"]),
        "repo": str(proj.get("repo") or ""),
        "lead_pane": proj.get("lead_pane"),
        "workspaces": sorted(str(w) for w in (proj.get("workspaces") or ()) if w),
    }


def _deserialize_project_ctx(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping) or not raw.get("checkout"):
        return None
    checkout = Path(str(raw["checkout"]))
    coord_dir = Path(str(raw["coord_dir"])) if raw.get("coord_dir") else _pick_coord_dir(checkout)
    coord_dirs = [Path(str(p)) for p in (raw.get("coord_dirs") or (coord_dir,))]
    return {
        "project_key": str(raw.get("project_key") or checkout.name),
        "checkout": checkout,
        "coord_dir": coord_dir,
        "coord_dirs": coord_dirs,
        "prefix": str(raw.get("prefix") or projects.charter_prefix(checkout) or checkout.name),
        "repo": str(raw.get("repo") or ""),
        "agents": [],
        "lead_pane": raw.get("lead_pane"),
        "workspaces": set(raw.get("workspaces") or (str(raw.get("project_key") or checkout.name),)),
    }


# -- background runner -------------------------------------------------------

class LeadWakeRunner(threading.Thread):
    """Single-backend watchdog/wake thread across all watched repositories (#247)."""

    def __init__(
        self,
        poller=None,
        *,
        interval: float = DEFAULT_INTERVAL_SECONDS,
        github_interval: float = 0.0,
        use_events: bool = True,
        clock=None,
        snapshot_fn=None,
        events_fn=None,
        read_screen_fn=None,
        screen_hash_fn=None,
        github_recent_fn=None,
        github_call_fn=None,
        github_comments_fn=None,
        privacy_scan_fn=None,
        send_now_fn=None,
        send_ntfy_fn=None,
        send_push_fn=None,
        pid_alive_fn=None,
        lead_status_fn=None,
        run_cmd_fn=None,
        load_reader=None,
        load_alert_enabled_fn=None,
        sync_home: Path | None = None,
        roles_script_fn=None,
        checkq_script_fn=None,
        projects_provider=None,
        env: Mapping[str, str] | None = None,
    ):
        super().__init__(daemon=True, name=THREAD_NAME)
        self.poller = poller
        self._interval = float(interval)
        self._github_interval = float(github_interval)
        self._use_events = bool(use_events)
        self._clock = clock or time.time
        self._snapshot_fn = snapshot_fn or terminal.snapshot
        self._events_fn = events_fn or terminal.events
        self._read_screen_fn = read_screen_fn or (lambda ref: terminal.read(ref, source="visible"))
        self._screen_hash_fn = screen_hash_fn or screen.screen_fingerprint
        self._github_recent_fn = github_recent_fn or github.recent_changes
        self._github_call_fn = github_call_fn or github.call
        self._github_comments_fn = github_comments_fn
        self._privacy_scan_fn = privacy_scan_fn
        self._send_now_fn = send_now_fn or outbox.send_now
        self._send_ntfy_fn = send_ntfy_fn or owner_nudge.send_urgent_ntfy
        self._send_push_fn = send_push_fn or web_push_runner.send_urgent_push
        self._pid_alive_fn = pid_alive_fn or collect.relays.alive
        self._lead_status_fn = lead_status_fn
        self._run_cmd_fn = run_cmd_fn or _default_run_cmd
        self._load_reader = load_reader
        self._load_alert_enabled_fn = load_alert_enabled_fn or (
            lambda: os.environ.get("LEAD_LOAD_ALERT", "").strip().lower() != "off"
        )
        self._sync_home = sync_home
        self._roles_script_fn = roles_script_fn or (
            lambda repo_dir: lead_paths.roles_script_path(repo_dir=repo_dir)
        )
        self._checkq_script_fn = checkq_script_fn or (
            lambda repo_dir: lead_paths.checkq_script_path(repo_dir=repo_dir)
        )
        self._projects_provider = projects_provider
        self._env = env

        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._event_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._pump_thread: threading.Thread | None = None

        self._events_supported = bool(self._use_events)
        self._reconnect_needed = False
        self._prev_agents: dict[str, dict[str, dict[str, Any]]] = {}
        self._repo_slug_cache: dict[str, str] = {}
        self._gh_issue_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._gh_issue_state_cache: dict[str, tuple[float, str]] = {}
        self._last_projects: dict[str, dict[str, Any]] = {}
        self._herdr_unavail_reported: set[str] = set()
        self._herdr_unavail_episode_ts: dict[str, float] = {}
        self._checked_startup_outage = False
        self._pending_outage_gap: float | None = None
        self._last_scan_at: float | None = None
        self._pane_statuses: dict[str, str] | None = None
        self._scan_lock = threading.Lock()

    def start(self) -> None:
        if self._use_events and self._pump_thread is None and not getattr(readonly, "ENABLED", False):
            pump = threading.Thread(target=self._events_pump, daemon=True, name=f"{THREAD_NAME}-events")
            self._pump_thread = pump
            pump.start()
        super().start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    def wake(self) -> None:
        """Ask the wake thread to inspect state cleanly outside callers holding locks."""
        self._wake_event.set()

    def last_scan_at(self) -> float | None:
        return self._last_scan_at

    def push_event(self, event: Any) -> None:
        """Inject a TerminalEvent (used by tests and the internal events pump)."""
        self._event_queue.put(_normalize_event(event))
        self._wake_event.set()

    def _events_pump(self) -> None:
        while not self._stop_event.is_set() and self._events_supported:
            try:
                stream = self._events_fn(reconnect=True, timeout=EVENTS_TIMEOUT_SECONDS)
                for ev in stream:
                    if self._stop_event.is_set():
                        return
                    self.push_event(ev)
                if not self._stop_event.is_set():
                    self._reconnect_needed = True
                    self._wake_event.set()
            except TerminalError as exc:
                if exc.kind == "unsupported":
                    self._events_supported = False
                    self._reconnect_needed = True
                    self._wake_event.set()
                    return
                self._reconnect_needed = True
                self._wake_event.set()
            except Exception as exc:
                LOG.warning("lead-wake: 终端事件流异常（%s）", type(exc).__name__)
                self._reconnect_needed = True
                self._wake_event.set()
            if not self._stop_event.is_set():
                self._stop_event.wait(timeout=EVENTS_RETRY_DELAY_SECONDS)

    def run(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            common.beats.begin(THREAD_NAME, step="scan")
            try:
                self.run_once()
            except Exception:
                LOG.exception("lead-wake 轮次出错")
            finally:
                common.beats.end(THREAD_NAME)
            self._wake_event.wait(timeout=self._interval)

    def run_once(self, *, now: float | None = None) -> dict[str, Any]:
        """Execute one complete wake/guard scan across all taken-over projects."""
        with self._scan_lock:
            ts = float(now if now is not None else self._clock())
            if getattr(readonly, "ENABLED", False):
                return {"skipped": "readonly", "woken": 0}

            pending_events = self._drain_events()
            reconnect_reconcile = self._reconnect_needed
            self._reconnect_needed = False

            snap, snap_ok = self._read_snapshot()
            self._pane_statuses = _build_pane_statuses(snap if snap_ok else None, pending_events)
            if not self._checked_startup_outage:
                prev_hb = store.db.lead_wake_heartbeat_get()
                is_outage, gap_val = domain.lead_wake.evaluate_outage_gap(prev_hb, ts)
                if snap_ok:
                    self._checked_startup_outage = True
                    if is_outage:
                        self._pending_outage_gap = gap_val

            if not snap_ok:
                woken_total = 0
                any_takeover = False
                known_list = self._known_projects_fallback()
                for proj in known_list:
                    project_key = proj["project_key"]
                    coord_dirs: list[Path] = proj["coord_dirs"]
                    prefix = proj["prefix"]
                    checkout: Path = proj["checkout"]
                    lead_pane = proj["lead_pane"]
                    takeover = is_takeover_enabled(
                        [project_key, *sorted(proj.get("workspaces") or ()), checkout.name, prefix],
                        coord_dirs=coord_dirs,
                        env=self._env,
                    )
                    if not takeover or is_legacy_watch_active(coord_dirs, pid_alive_fn=self._pid_alive_fn):
                        continue
                    any_takeover = True
                    if project_key in self._herdr_unavail_reported:
                        continue
                    ep_ts = self._herdr_unavail_episode_ts.setdefault(project_key, ts)
                    text = domain.lead_wake.format_guard_wake_text(
                        "watch", "herdr_unavailable", "herdr 调不通，本轮没查工人"
                    )
                    dkey = f"guard:{project_key}:watch:herdr_unavailable:{int(ep_ts)}"
                    st = self._deliver_wake_status(
                        project_key=project_key,
                        lead_pane=lead_pane,
                        text=text,
                        dedup_key=dkey,
                        kind="herdr_unavailable",
                        now=ts,
                    )
                    if st == "sent":
                        woken_total += 1
                        self._herdr_unavail_reported.add(project_key)
                    elif st == "deduped":
                        self._herdr_unavail_reported.add(project_key)
                self._last_scan_at = ts
                return {
                    "woken": woken_total,
                    "outage_push": False,
                    "projects": len(known_list),
                    "takeover": any_takeover,
                    "snapshot_failed": True,
                }

            project_list = self._discover_projects(snap)
            self._remember_projects(project_list, now=ts)
            any_takeover = False
            woken_total = 0
            first_lead: tuple[str, str, Path, Path] | None = None
            watched_projects: set[str] = set()
            taken_over_keys: list[str] = []

            for proj in project_list:
                project_key = proj["project_key"]
                coord_dirs: list[Path] = proj["coord_dirs"]
                prefix = proj["prefix"]
                checkout: Path = proj["checkout"]
                lead_pane = proj["lead_pane"]

                self._herdr_unavail_reported.discard(project_key)
                self._herdr_unavail_episode_ts.pop(project_key, None)

                takeover = is_takeover_enabled(
                    [project_key, *sorted(proj.get("workspaces") or ()), checkout.name, prefix],
                    coord_dirs=coord_dirs,
                    env=self._env,
                )
                if not takeover:
                    continue
                if is_legacy_watch_active(coord_dirs, pid_alive_fn=self._pid_alive_fn):
                    LOG.debug("lead-wake: %s 检测到旧 watch.py 在跑，跳过本轮叫醒", project_key)
                    continue

                any_takeover = True
                taken_over_keys.append(project_key)
                watched_projects.add(os.path.realpath(checkout))
                watched_projects.add(project_key)
                watched_projects.update(str(w) for w in (proj.get("workspaces") or ()) if w)

                if lead_pane and first_lead is None:
                    first_lead = (project_key, lead_pane, proj["coord_dir"], checkout)

                proj_events = self._events_for_project(pending_events, proj)
                woken_here = self._scan_project(
                    proj,
                    proj_events,
                    reconnect_reconcile=reconnect_reconcile,
                    outage_catchup=self._pending_outage_gap is not None,
                    now=ts,
                )
                woken_total += woken_here

            if any_takeover and first_lead is not None and self._load_alert_enabled_fn():
                load_woken = self._run_load_alert(
                    project_key=first_lead[0],
                    lead_pane=first_lead[1],
                    coord_dir=first_lead[2],
                    checkout=first_lead[3],
                    now=ts,
                )
                woken_total += load_woken

            outage_push_sent = False
            if self._pending_outage_gap is not None:
                if woken_total > 0:
                    notify_outage_catchup(
                        self._pending_outage_gap,
                        woken_total,
                        send_ntfy_fn=self._send_ntfy_fn,
                        send_push_fn=self._send_push_fn,
                    )
                    outage_push_sent = True
                    self._pending_outage_gap = None
                elif not self._has_pending_retries(taken_over_keys):
                    self._pending_outage_gap = None

            store.db.lead_wake_heartbeat_set(ts, projects=watched_projects)
            self._last_scan_at = ts
            return {
                "woken": woken_total,
                "outage_push": outage_push_sent,
                "projects": len(project_list),
                "takeover": any_takeover,
            }

    def _has_pending_retries(self, project_keys: Sequence[str]) -> bool:
        for pk in project_keys:
            if store.db.lead_wake_state_get(f"s1_pending:{pk}"):
                return True
            if store.db.lead_wake_state_get(f"s3_batch:{pk}"):
                return True
            s4 = store.db.lead_wake_state_get(f"s4:{pk}")
            if isinstance(s4, Mapping) and s4.get("pending"):
                return True
            if store.db.lead_wake_state_get(f"guard_pending:{pk}"):
                return True
        return False

    def _remember_projects(self, project_list: Sequence[Mapping[str, Any]], *, now: float) -> None:
        if not project_list:
            return
        serialized: dict[str, dict[str, Any]] = {}
        for proj in project_list:
            pk = str(proj["project_key"])
            self._last_projects[pk] = dict(proj)
            serialized[pk] = _serialize_project_ctx(proj)
        prev = store.db.lead_wake_state_get("known_projects")
        if prev != serialized:
            store.db.lead_wake_state_set("known_projects", serialized, now=now)

    def _known_projects_fallback(self) -> list[dict[str, Any]]:
        if self._last_projects:
            return [dict(v) for v in sorted(self._last_projects.values(), key=lambda p: p["project_key"])]
        stored = store.db.lead_wake_state_get("known_projects")
        if isinstance(stored, Mapping):
            items = [_deserialize_project_ctx(v) for v in stored.values()]
            valid = [item for item in items if item is not None]
            valid.sort(key=lambda p: p["project_key"])
            if valid:
                return valid
        found: list[dict[str, Any]] = []
        if self.poller is not None and getattr(self.poller, "lock", None) is not None:
            with self.poller.lock:
                pfacts = getattr(self.poller, "facts", None) or {}
                coord_map = pfacts.get("coord_dirs") or {}
                repo_map = (pfacts.get("github") or {}).get("repos") or {}
                for ws, cdirs in coord_map.items():
                    if not cdirs:
                        continue
                    cpath = Path(str(cdirs[0]))
                    checkout = cpath.parent.parent if len(cpath.parents) >= 2 else cpath.parent
                    prefix = projects.charter_prefix(checkout) or checkout.name
                    found.append({
                        "project_key": checkout.name,
                        "checkout": checkout,
                        "coord_dir": _pick_coord_dir(checkout),
                        "coord_dirs": [Path(str(p)) for p in cdirs],
                        "prefix": prefix,
                        "repo": str(repo_map.get(ws) or self._resolve_repo_slug(checkout)),
                        "agents": [],
                        "lead_pane": None,
                        "workspaces": {str(ws), checkout.name},
                    })
        found.sort(key=lambda p: p["project_key"])
        return found

    def _drain_events(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        while True:
            try:
                events.append(self._event_queue.get_nowait())
            except queue.Empty:
                break
        return events

    def _read_snapshot(self) -> tuple[dict[str, Any], bool]:
        try:
            snap = self._snapshot_fn()
            if isinstance(snap, dict):
                return snap, True
            return {}, False
        except TerminalError as exc:
            LOG.info("lead-wake: 获取终端快照失败（%s）", exc.kind)
            return {}, False
        except Exception as exc:
            LOG.warning("lead-wake: 获取终端快照异常（%s）", type(exc).__name__)
            return {}, False

    def _discover_projects(self, snap: Mapping[str, Any]) -> list[dict[str, Any]]:
        agents = [ag for ag in (snap.get("agents") or ()) if isinstance(ag, Mapping)]
        panes = [p for p in (snap.get("panes") or ()) if isinstance(p, Mapping)]
        if callable(self._projects_provider):
            provided = self._projects_provider(snap, self.poller)
            return [self._normalize_project_ctx(item, agents) for item in provided]

        ws_labels: dict[str, str] = {}
        for ws_entry in snap.get("workspaces") or ():
            if isinstance(ws_entry, Mapping):
                wid = str(ws_entry.get("workspace_id") or "").strip()
                lbl = str(ws_entry.get("label") or "").strip()
                if wid and lbl:
                    ws_labels[wid] = lbl

        poller_roots: dict[str, Path] = {}
        poller_prefixes: dict[str, str] = {}
        poller_repos: dict[str, str] = {}
        if self.poller is not None and getattr(self.poller, "lock", None) is not None:
            with self.poller.lock:
                psnap = getattr(self.poller, "snap", None) or {}
                for ws, root in (psnap.get("repos") or {}).items():
                    if root:
                        poller_roots[str(ws)] = Path(root)
                gh = psnap.get("gh") or {}
                if isinstance(gh, Mapping):
                    for ws, slug in (gh.get("repos") or {}).items():
                        if isinstance(slug, str) and slug:
                            poller_repos[str(ws)] = slug
                pfacts = getattr(self.poller, "facts", None) or {}
                for ws, cdirs in (pfacts.get("coord_dirs") or {}).items():
                    if cdirs:
                        cpath = Path(str(cdirs[0]))
                        if len(cpath.parents) >= 2:
                            poller_roots.setdefault(str(ws), cpath.parent.parent)
                pgh = pfacts.get("github") or {}
                if isinstance(pgh, Mapping):
                    for ws, slug in (pgh.get("repos") or {}).items():
                        if isinstance(slug, str) and slug:
                            poller_repos.setdefault(str(ws), slug)

        grouped: dict[str, dict[str, Any]] = {}
        items_with_kind = [*( (ag, True) for ag in agents ), *( (pn, False) for pn in panes )]
        for item, is_agent in items_with_kind:
            ws_id = str(item.get("workspace_id") or "").strip()
            ws_legacy = str(item.get("workspace") or "").strip()
            ws_label = ws_labels.get(ws_id, "")
            checkout = _checkout_for_item(item)
            if checkout is None:
                for key in (ws_id, ws_label, ws_legacy):
                    if key and key in poller_roots:
                        checkout = poller_roots[key]
                        break
            if checkout is None:
                continue
            real_root = os.path.realpath(checkout)
            project_key = ws_legacy or ws_label or checkout.name or ws_id
            ctx = grouped.get(real_root)
            if ctx is None:
                coord_dirs = _coord_dirs_for(checkout)
                prefix = (
                    poller_prefixes.get(project_key)
                    or poller_prefixes.get(ws_id)
                    or projects.charter_prefix(checkout)
                    or checkout.name
                )
                slug = (
                    poller_repos.get(project_key)
                    or poller_repos.get(ws_id)
                    or poller_repos.get(ws_label)
                    or self._resolve_repo_slug(checkout)
                )
                ctx = {
                    "project_key": project_key,
                    "checkout": checkout,
                    "coord_dir": _pick_coord_dir(checkout),
                    "coord_dirs": coord_dirs,
                    "prefix": prefix,
                    "repo": slug,
                    "agents": [],
                    "workspaces": set(),
                }
                grouped[real_root] = ctx
            if is_agent:
                ctx["agents"].append(dict(item))
            for ws_token in (project_key, ws_id, ws_label, ws_legacy, checkout.name):
                if ws_token:
                    ctx["workspaces"].add(ws_token)

        result: list[dict[str, Any]] = []
        for ctx in grouped.values():
            ctx["lead_pane"] = _lead_pane_for(ctx["agents"])
            result.append(ctx)
        result.sort(key=lambda item: item["project_key"])
        return result

    def _normalize_project_ctx(self, raw: Mapping[str, Any], snap_agents: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        checkout = Path(raw["checkout"])
        coord_dir = Path(raw["coord_dir"]) if raw.get("coord_dir") else _pick_coord_dir(checkout)
        coord_dirs = [Path(p) for p in raw.get("coord_dirs", (coord_dir,))]
        project_key = str(raw.get("project_key") or checkout.name)
        prefix = str(raw.get("prefix") or projects.charter_prefix(checkout) or checkout.name)
        repo = str(raw.get("repo") or self._resolve_repo_slug(checkout) or "")
        workspaces = set(raw.get("workspaces") or (project_key, checkout.name))
        proj_agents = list(raw.get("agents") or ())
        if not proj_agents and snap_agents:
            proj_agents = [
                dict(ag)
                for ag in snap_agents
                if _item_matches_checkout(ag, checkout, workspaces)
            ]
        lead_pane = raw.get("lead_pane") or _lead_pane_for(proj_agents)
        return {
            "project_key": project_key,
            "checkout": checkout,
            "coord_dir": coord_dir,
            "coord_dirs": coord_dirs,
            "prefix": prefix,
            "repo": repo,
            "agents": proj_agents,
            "lead_pane": lead_pane,
            "workspaces": workspaces,
        }

    def _resolve_repo_slug(self, checkout: Path) -> str:
        real = os.path.realpath(checkout)
        if real in self._repo_slug_cache:
            return self._repo_slug_cache[real]
        code, out, _ = self._run_cmd_fn(["git", "-C", str(checkout), "remote", "get-url", "origin"])
        slug = ""
        if code == 0 and out:
            m = GITHUB_SLUG_RE.search(out.strip())
            if m:
                slug = m.group(1)
        self._repo_slug_cache[real] = slug
        return slug

    def _events_for_project(
        self,
        events: Sequence[Mapping[str, Any]],
        proj: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        if not events:
            return []
        known_refs = {str(ag.get("pane_id") or "") for ag in proj["agents"] if ag.get("pane_id")}
        prev_agents = self._prev_agents.get(proj["project_key"])
        if prev_agents is None:
            prev_agents = store.db.lead_wake_state_get(f"s1_agents:{proj['project_key']}") or {}
        if isinstance(prev_agents, Mapping):
            known_refs |= set(prev_agents.keys())
        workspaces = proj.get("workspaces") or {proj["project_key"]}
        prefix = proj["prefix"]
        matched: list[dict[str, Any]] = []
        for ev in events:
            ref = str(ev.get("ref") or "")
            place = str(ev.get("project") or ev.get("place") or "")
            labels = ev.get("labels") if isinstance(ev.get("labels"), Mapping) else {}
            ev_ws = str(labels.get("workspace") or labels.get("project") or "")
            name = str(ev.get("name") or "")
            if (
                (ref and ref in known_refs)
                or (place and place in workspaces)
                or (ev_ws and ev_ws in workspaces)
                or (name and prefix and (name.startswith(f"{prefix}-") or name.startswith(f"lead-{prefix}")))
            ):
                matched.append(dict(ev))
        return matched

    def _pane_status(self, pane_id: str) -> str:
        if callable(self._lead_status_fn):
            try:
                return str(self._lead_status_fn(pane_id) or "").strip().lower()
            except Exception:
                return ""
        if self._pane_statuses is not None:
            return self._pane_statuses.get(pane_id, "")
        snap, snap_ok = self._read_snapshot()
        if not snap_ok:
            return ""
        return _build_pane_statuses(snap).get(pane_id, "")

    def _deliver_wake_status(
        self,
        *,
        project_key: str,
        lead_pane: str | None,
        text: str,
        dedup_key: str | None,
        kind: str,
        issue: int | None = None,
        now: float,
    ) -> str:
        """Send wake and return `'sent'`, `'deduped'`, or `'failed'`."""
        if project_key and is_handover_suppressed(project_key, now=now):
            LOG.info("lead-wake: %s 正在交接中，跳过 %s 唤醒投递", project_key, kind)
            return "failed"
        target_pane = str(lead_pane or "").strip()
        if not target_pane:
            LOG.info("lead-wake: %s 没有在线领队窗格，暂缓发送 %s", project_key, kind)
            return "failed"
        if self._pane_status(target_pane) == "blocked":
            LOG.info("lead-wake: %s 领队窗格 %s 处于 blocked，暂缓发送 %s", project_key, target_pane, kind)
            return "failed"
        if dedup_key and was_woken(dedup_key):
            return "deduped"
        try:
            sent = send_lead_wake(
                project_key,
                target_pane,
                text,
                dedup_key=dedup_key,
                kind=kind,
                source=f"lead_wake:{kind}",
                issue=issue,
                poller=self.poller,
                now=now,
                send_now_fn=self._send_now_fn,
            )
            return "sent" if sent is not None else "failed"
        except TerminalError as exc:
            LOG.warning("lead-wake: 给 %s 发唤醒失败（%s）", project_key, exc.kind)
            return "failed"

    def _deliver_wake(
        self,
        *,
        project_key: str,
        lead_pane: str | None,
        text: str,
        dedup_key: str | None,
        kind: str,
        issue: int | None = None,
        now: float,
    ) -> bool:
        return (
            self._deliver_wake_status(
                project_key=project_key,
                lead_pane=lead_pane,
                text=text,
                dedup_key=dedup_key,
                kind=kind,
                issue=issue,
                now=now,
            )
            == "sent"
        )

    def _scan_project(
        self,
        proj: Mapping[str, Any],
        proj_events: Sequence[Mapping[str, Any]],
        *,
        reconnect_reconcile: bool,
        outage_catchup: bool,
        now: float,
    ) -> int:
        project_key = proj["project_key"]
        coord_dir: Path = proj["coord_dir"]
        coord_dirs: Sequence[Path] = proj.get("coord_dirs") or (coord_dir,)
        checkout: Path = proj["checkout"]
        prefix: str = proj["prefix"]
        repo_slug: str = proj["repo"]
        lead_pane: str | None = proj["lead_pane"]
        agents: list[dict[str, Any]] = proj["agents"]

        relay_states, relay_logs = _read_relay_states(coord_dir)
        red_markers = _read_red_markers(coord_dir)
        running_procs = self._running_processes()
        woken_count = 0

        # 1. holds.json release pass (persist removals only for successfully delivered holds)
        holds_path = coord_dir / "holds.json"
        holds_data = _read_json_dict(holds_path)
        hold_alerts, held, next_holds = domain.lead_wake.evaluate_holds(
            holds_data,
            relay_states=relay_states,
            issue_closed_fn=lambda iss: self._is_issue_closed(iss, repo_slug, checkout, now=now),
            now=now,
        )
        if next_holds is not None:
            holds_to_save = dict(holds_data)
            held_mutable = set(held)
            for target, kind, msg in hold_alerts:
                text = domain.lead_wake.format_guard_wake_text(target, kind, msg)
                dkey = f"guard:{project_key}:{target}:{kind}:{int(now)}"
                status = self._deliver_wake_status(
                    project_key=project_key,
                    lead_pane=lead_pane,
                    text=text,
                    dedup_key=dkey,
                    kind=kind,
                    now=now,
                )
                iss_key = target.split("-", 1)[1] if target.startswith("relay-") else ""
                if status == "sent":
                    woken_count += 1
                if status in ("sent", "deduped"):
                    if iss_key:
                        holds_to_save.pop(iss_key, None)
                else:
                    if iss_key.isdigit():
                        held_mutable.add(int(iss_key))
            held = frozenset(held_mutable)
            if holds_to_save != holds_data:
                _write_json_atomic(holds_path, holds_to_save)

        # 2. Signal 1: blocked, error, unexpected exit (stream events + persisted/herdr diff + retry queue)
        handover = is_handover_suppressed(project_key, now=now) or (
            checkout.name != project_key and is_handover_suppressed(checkout.name, now=now)
        )
        s1_pending_key = f"s1_pending:{project_key}"
        s1_agents_key = f"s1_agents:{project_key}"
        raw_pending_s1 = store.db.lead_wake_state_get(s1_pending_key, [])
        pending_s1 = [dict(x) for x in raw_pending_s1 if isinstance(x, Mapping)] if isinstance(raw_pending_s1, list) else []

        recent_activity: dict[str, float] = {}
        new_s1_alerts: list[dict[str, Any]] = []
        handled_in_round: set[tuple[str, str]] = set()
        for ev in proj_events:
            ref = str(ev.get("ref") or "")
            ev_type = str(ev.get("type") or "").strip().lower()
            if ref and ev_type in ("status", "turn", "blocked", "error"):
                ev_ts = domain.lead_wake.parse_timestamp(ev.get("changed_at")) or now
                recent_activity[ref] = max(recent_activity.get(ref, 0.0), ev_ts)
            alert = domain.lead_wake.evaluate_terminal_event(
                ev,
                prefix=prefix,
                project_key=project_key,
                relay_states=relay_states,
                held=held,
                handover_suppressed=handover,
                now=now,
            )
            if alert is not None:
                new_s1_alerts.append(alert)
                if ref:
                    handled_in_round.add((ref, alert["kind"]))
                handled_in_round.add((str(alert.get("target") or ""), alert["kind"]))

        curr_agents_map = {
            str(ag.get("pane_id") or ag.get("name") or i): _comparable_agent_entry(ag)
            for i, ag in enumerate(agents)
        }
        prev_agents_map = self._prev_agents.get(project_key)
        loaded_from_db = False
        if prev_agents_map is None:
            stored_agents = store.db.lead_wake_state_get(s1_agents_key)
            if isinstance(stored_agents, Mapping):
                prev_agents_map = {str(k): dict(v) for k, v in stored_agents.items() if isinstance(v, Mapping)}
                loaded_from_db = True

        if prev_agents_map is not None:
            need_diff_all = reconnect_reconcile or outage_catchup or not self._events_supported or loaded_from_db
            if need_diff_all:
                diff_prev = prev_agents_map
                diff_curr = curr_agents_map
            else:
                # In dual-world mode, hc emits events while herdr relies on snapshot diff.
                diff_prev = {k: v for k, v in prev_agents_map.items() if _pane_world(v) == "herdr"}
                diff_curr = {k: v for k, v in curr_agents_map.items() if _pane_world(v) == "herdr"}
            if diff_prev or diff_curr:
                for alert in domain.lead_wake.diff_snapshot_alerts(
                    diff_prev,
                    diff_curr,
                    prefix=prefix,
                    project_key=project_key,
                    relay_states=relay_states,
                    held=held,
                    handover_suppressed=handover,
                    now=now,
                ):
                    target_key = (str(alert.get("target") or ""), alert["kind"])
                    if target_key in handled_in_round:
                        continue
                    new_s1_alerts.append(alert)

        combined_s1: list[dict[str, Any]] = []
        seen_s1_keys: set[str] = set()
        for alert in [*pending_s1, *new_s1_alerts]:
            dk = str(alert.get("dedup_key") or "")
            if dk and dk in seen_s1_keys:
                continue
            if dk:
                seen_s1_keys.add(dk)
            combined_s1.append(alert)

        next_pending_s1: list[dict[str, Any]] = []
        for alert in combined_s1:
            st = self._deliver_wake_status(
                project_key=project_key,
                lead_pane=lead_pane,
                text=alert["text"],
                dedup_key=alert.get("dedup_key"),
                kind=alert["kind"],
                issue=alert.get("issue"),
                now=now,
            )
            if st == "sent":
                woken_count += 1
            elif st == "failed":
                next_pending_s1.append(alert)

        if next_pending_s1:
            store.db.lead_wake_state_set(s1_pending_key, next_pending_s1, now=now)
        elif pending_s1:
            store.db.lead_wake_state_delete(s1_pending_key)

        self._prev_agents[project_key] = curr_agents_map
        store.db.lead_wake_state_set(s1_agents_key, curr_agents_map, now=now)

        # 3. Signal 2: working >= 60m stall detection (status/turn unchanged, no screen read)
        s2_key = f"s2:{project_key}"
        s2_prev = store.db.lead_wake_state_get(s2_key, {})
        next_tracker, stall_alerts = domain.lead_wake.update_working_tracker(
            s2_prev,
            agents,
            prefix=prefix,
            project_key=project_key,
            now=now,
            recent_activity_at=recent_activity,
        )
        alerts_to_deliver: list[tuple[str, dict[str, Any]]] = [
            (pane_key, dict(entry["pending_alert"]))
            for pane_key, entry in next_tracker.items()
            if isinstance(entry.get("pending_alert"), Mapping)
        ]
        alerts_to_deliver.extend(
            (str(alert.get("pane") or ""), alert)
            for alert in stall_alerts
        )
        for pane, stall_alert in alerts_to_deliver:
            st = self._deliver_wake_status(
                project_key=project_key,
                lead_pane=lead_pane,
                text=str(stall_alert["text"]),
                dedup_key=stall_alert.get("dedup_key"),
                kind=str(stall_alert["kind"]),
                issue=stall_alert.get("issue"),
                now=now,
            )
            entry = next_tracker.get(pane)
            if st == "sent":
                woken_count += 1
            if entry is not None:
                if st in ("sent", "deduped"):
                    entry["stall_reported"] = True
                    entry["pending_alert"] = None
                else:
                    entry["stall_reported"] = False
                    entry["pending_alert"] = dict(stall_alert)
        store.db.lead_wake_state_set(s2_key, next_tracker, now=now)

        # 4. Signal 3: relay wakes, merged (batched), red markers
        s3_key = f"s3:{project_key}"
        s3_batch_key = f"s3_batch:{project_key}"
        s3_cursor = store.db.lead_wake_state_get(s3_key)
        if s3_cursor is None:
            search_dirs = [
                coord_dir,
                *(d for d in coord_dirs if os.path.realpath(d) != os.path.realpath(coord_dir)),
            ]
            s3_cursor = _import_watch_cursor(search_dirs)
        s3_events, next_s3_cursor = domain.lead_wake.evaluate_relay_and_red_events(
            relay_states,
            project_key=project_key,
            relay_logs=relay_logs,
            red_markers=red_markers,
            held=held,
            prev_cursor=s3_cursor,
            now=now,
        )
        pending_batch = store.db.lead_wake_state_get(s3_batch_key)
        next_batch, flushed_s3 = domain.lead_wake.advance_merge_batch(
            pending_batch,
            s3_events,
            project_key=project_key,
            now=now,
        )

        merge_failed = False
        failed_wake_issues: set[str] = set()
        failed_red_names: set[str] = set()
        for ev in flushed_s3:
            st = self._deliver_wake_status(
                project_key=project_key,
                lead_pane=lead_pane,
                text=ev["text"],
                dedup_key=ev["dedup_key"],
                kind=ev["event_kind"],
                issue=ev.get("issue"),
                now=now,
            )
            if st == "sent":
                woken_count += 1
            elif st == "failed":
                ek = ev.get("event_kind")
                if ek in ("merged_event", "merged_batch"):
                    merge_failed = True
                elif ek == "wake_event" and ev.get("issue") is not None:
                    failed_wake_issues.add(str(ev["issue"]))
                elif ek == "red_event" and ev.get("target"):
                    failed_red_names.add(str(ev["target"]))

        if merge_failed:
            retry_items: list[dict[str, Any]] = []
            retry_keys: set[str] = set()
            for item in [
                *((pending_batch or {}).get("items") or ()),
                *(e for e in s3_events if e.get("event_kind") == "merged_event"),
            ]:
                if not isinstance(item, Mapping):
                    continue
                dk = str(item.get("dedup_key") or "")
                if dk and dk in retry_keys:
                    continue
                if dk:
                    retry_keys.add(dk)
                retry_items.append(dict(item))
            if retry_items:
                deadline = (pending_batch or {}).get("deadline")
                store.db.lead_wake_state_set(
                    s3_batch_key,
                    {"items": retry_items, "deadline": float(deadline) if deadline is not None else now},
                    now=now,
                )
        elif next_batch is None:
            store.db.lead_wake_state_delete(s3_batch_key)
        else:
            store.db.lead_wake_state_set(s3_batch_key, next_batch, now=now)

        prev_cur = s3_cursor if isinstance(s3_cursor, Mapping) else {}
        prev_wakes = prev_cur.get("seen_wakes") if isinstance(prev_cur.get("seen_wakes"), Mapping) else {}
        prev_red = prev_cur.get("seen_red") if isinstance(prev_cur.get("seen_red"), Mapping) else {}
        prev_epochs = prev_cur.get("red_epochs") if isinstance(prev_cur.get("red_epochs"), Mapping) else {}
        for iss_key in failed_wake_issues:
            if iss_key in prev_wakes:
                next_s3_cursor["seen_wakes"][iss_key] = prev_wakes[iss_key]
            else:
                next_s3_cursor["seen_wakes"].pop(iss_key, None)
        for red_name in failed_red_names:
            if red_name in prev_red:
                next_s3_cursor["seen_red"][red_name] = prev_red[red_name]
            else:
                next_s3_cursor["seen_red"].pop(red_name, None)
            if red_name in prev_epochs:
                next_s3_cursor["red_epochs"][red_name] = prev_epochs[red_name]
            else:
                next_s3_cursor["red_epochs"].pop(red_name, None)
        store.db.lead_wake_state_set(s3_key, next_s3_cursor, now=now)

        # 5. Signal 4: GitHub ETag conditional issue scan (replaces --wait-new)
        woken_count += self._run_github_scan(
            project_key=project_key,
            coord_dir=coord_dir,
            coord_dirs=coord_dirs,
            checkout=checkout,
            repo_slug=repo_slug,
            lead_pane=lead_pane,
            force_check=outage_catchup,
            now=now,
        )

        # 6. Migrated guard passes: auto relay-restart + 10-min unhandled wake + idle/blocked no relay + unsure + bg sync + project gate
        working_issues = {
            parsed["issue"]
            for ag in agents
            if str(ag.get("agent_status") or ag.get("status") or "").strip().lower() == "working"
            and (parsed := domain.lead_wake.classify_terminal_role(str(ag.get("name") or ag.get("label") or ""), prefix=prefix))
            and parsed.get("issue") is not None
        }
        relay_guard_key = f"guard_relay:{project_key}"
        guard_pending_key = f"guard_pending:{project_key}"
        prev_relay_guard = store.db.lead_wake_state_get(relay_guard_key, {})
        raw_guard_pending = store.db.lead_wake_state_get(guard_pending_key, [])
        pending_guard = [dict(x) for x in raw_guard_pending if isinstance(x, Mapping)] if isinstance(raw_guard_pending, list) else []

        stuck_alerts, to_restart, next_relay_guard = domain.lead_wake.plan_dead_relays(
            relay_states,
            alive_fn=lambda iss, state_pid: self._relay_alive(iss, state_pid, running_procs, prefix),
            issue_state_fn=lambda iss: self._issue_state(iss, repo_slug, checkout, now=now),
            log_tail_fn=lambda iss: domain.lead_wake.last_line(relay_logs.get(iss, "")) or "没有输出",
            prev_state=prev_relay_guard,
            held=held,
            now=now,
        )
        for iss_num in to_restart:
            script = self._roles_script_fn(checkout)
            if script is None or not Path(script).is_file():
                code, out, err = 1, "", "failed: roles.py not found"
            else:
                code, out, err = self._run_cmd_fn(
                    [str(sys.executable), str(script), "relay-restart", "--prefix", prefix, "--issue", str(iss_num)],
                    cwd=str(checkout),
                )
            result = domain.lead_wake.last_line(out, err) or f"exit {code}"
            tail = domain.lead_wake.last_line(relay_logs.get(iss_num, "")) or "没有输出"
            restarted_alert = domain.lead_wake.apply_restart_result(
                next_relay_guard,
                iss_num,
                code=code,
                result=result,
                log_tail=tail,
                now=now,
            )
            if restarted_alert is not None:
                stuck_alerts.append(restarted_alert)
        store.db.lead_wake_state_set(relay_guard_key, next_relay_guard, now=now)

        stuck_items: list[dict[str, Any]] = [
            {
                "target": target,
                "kind": kind,
                "text": domain.lead_wake.format_guard_wake_text(target, kind, msg),
                "dedup_key": f"guard:{project_key}:{target}:{kind}:{int(now // domain.lead_wake.AUTO_RESTART_WINDOW_SECONDS)}",
            }
            for target, kind, msg in stuck_alerts
        ]
        next_guard_pending: list[dict[str, Any]] = []
        seen_guard_keys: set[str] = set()
        for item in [*pending_guard, *stuck_items]:
            dk = str(item.get("dedup_key") or "")
            if dk and dk in seen_guard_keys:
                continue
            if dk:
                seen_guard_keys.add(dk)
            st = self._deliver_wake_status(
                project_key=project_key,
                lead_pane=lead_pane,
                text=str(item["text"]),
                dedup_key=dk or None,
                kind=str(item["kind"]),
                now=now,
            )
            if st == "sent":
                woken_count += 1
            elif st == "failed":
                next_guard_pending.append(item)
        if next_guard_pending:
            store.db.lead_wake_state_set(guard_pending_key, next_guard_pending, now=now)
        elif pending_guard:
            store.db.lead_wake_state_delete(guard_pending_key)

        unhandled_items = domain.lead_wake.evaluate_unhandled_wakes(
            relay_states,
            held=held,
            working_issues=working_issues,
            facts_fn=lambda iss, st, woken_at: self._unhandled_facts(iss, st, woken_at, repo_slug, checkout, now),
            detail_fn=lambda iss, reason: domain.lead_wake.extract_wake_detail(relay_logs.get(iss, ""), reason),
            now=now,
        )
        for item in unhandled_items:
            iss_num = item["issue"]
            unhandled_key = f"guard:{project_key}:{item['target']}:unhandled_wake:{item['woken_at']}"
            if was_woken(unhandled_key):
                continue
            if was_woken(
                "",
                project=project_key,
                issue=iss_num,
                kinds=("wait_20m", "wait"),
                within_seconds=domain.lead_wake.UNHANDLED_WAKE_SECONDS,
                now=now,
            ):
                continue
            if was_woken(f"wait:{project_key}:{iss_num}", within_seconds=domain.lead_wake.UNHANDLED_WAKE_SECONDS, now=now):
                continue
            text = domain.lead_wake.format_guard_wake_text(item["target"], item["kind"], item["message"])
            if (
                self._deliver_wake_status(
                    project_key=project_key,
                    lead_pane=lead_pane,
                    text=text,
                    dedup_key=unhandled_key,
                    kind="unhandled_wake",
                    issue=iss_num,
                    now=now,
                )
                == "sent"
            ):
                woken_count += 1

        # Idle/done/blocked >= 10m without a living relay (watch.py scan_once)
        idle_guard_key = f"idle_guard:{project_key}"
        prev_idle_guard = store.db.lead_wake_state_get(idle_guard_key, {})
        idle_candidates, next_idle_workers, next_idle_reported = domain.lead_wake.evaluate_idle_blocked_workers(
            prev_idle_guard,
            agents,
            prefix=prefix,
            project_key=project_key,
            relay_states=relay_states,
            held=held,
            alive_fn=lambda iss, state_pid: self._relay_alive(iss, state_pid, running_procs, prefix),
            read_screen_fn=self._safe_read_screen,
            screen_hash_fn=self._screen_hash_fn,
            now=now,
        )
        for cand in idle_candidates:
            text = domain.lead_wake.format_guard_wake_text(cand["target"], cand["kind"], cand["message"])
            st = self._deliver_wake_status(
                project_key=project_key,
                lead_pane=lead_pane,
                text=text,
                dedup_key=cand["dedup_key"],
                kind=cand["kind"],
                issue=cand.get("issue"),
                now=now,
            )
            if st == "sent":
                woken_count += 1
            if st in ("sent", "deduped"):
                next_idle_reported[cand["report_key"]] = cand["message"]
        store.db.lead_wake_state_set(
            idle_guard_key,
            {"workers": next_idle_workers, "reported": next_idle_reported},
            now=now,
        )

        # Unsure pile > 10 alert
        unsure_summary = _read_json_dict(coord_dir / "unsure-summary.json")
        for target, kind, msg in domain.lead_wake.evaluate_unsure_pile(unsure_summary):
            text = domain.lead_wake.format_guard_wake_text(target, kind, msg)
            dkey = f"guard:{project_key}:{target}"
            if self._deliver_wake_status(project_key=project_key, lead_pane=lead_pane, text=text, dedup_key=dkey, kind=kind, now=now) == "sent":
                woken_count += 1

        # Background sync & project gate (~/.ng-skill-sync read-only; silent [] if missing)
        for target, kind, msg in self._run_sync_passes(checkout, now):
            text = domain.lead_wake.format_guard_wake_text(target, kind, msg)
            dkey = f"guard:{project_key}:{target}:{kind}"
            if self._deliver_wake_status(project_key=project_key, lead_pane=lead_pane, text=text, dedup_key=dkey, kind=kind, now=now) == "sent":
                woken_count += 1

        return woken_count

    def _safe_read_screen(self, pane: str) -> str | None:
        try:
            return self._read_screen_fn(pane)
        except Exception as exc:
            LOG.info("lead-wake: 读屏 %s 失败（%s）", pane, type(exc).__name__)
            return None

    def _title_fn_for_project(self, coord_dirs: Sequence[Path], checkout: Path):
        scan_privacy, since_ts, setting_error = _load_privacy_settings(coord_dirs)
        if not scan_privacy:
            return None
        script = _resolve_privacy_scan_script(checkout)

        def _title_fn(iss: Mapping[str, Any], _labels: Sequence[str]) -> tuple[str, str, bool]:
            raw_title = str(iss.get("title") or "").strip()
            if setting_error:
                return "***", "隐私=没有结论", False
            created_ts = domain.lead_wake.parse_timestamp(iss.get("createdAt") or iss.get("created_at"))
            if since_ts is not None and created_ts is not None and created_ts < since_ts:
                return raw_title, "", True
            if callable(self._privacy_scan_fn):
                try:
                    classes = [str(c) for c in (self._privacy_scan_fn(iss, checkout) or ()) if str(c).strip()]
                except Exception:
                    return "***", "隐私=没有结论", False
                if classes:
                    return "***", f"隐私={','.join(dict.fromkeys(classes))}", False
                return raw_title, "", True
            if script is None:
                return "***", "隐私=没有结论", False
            text = f"{iss.get('title') or ''}\n\n{iss.get('body') or ''}".replace("\r\n", "\n")
            child_env = {**os.environ, **self._env} if self._env is not None else None
            try:
                res = subprocess.run(
                    [sys.executable, "-I", str(script), "text"],
                    input=text.encode("utf-8", "replace"),
                    capture_output=True,
                    timeout=SUBPROCESS_TIMEOUT_SECONDS,
                    cwd=str(checkout) if checkout.is_dir() else None,
                    env=child_env,
                )
            except (OSError, subprocess.TimeoutExpired):
                return "***", "隐私=没有结论", False
            out_text = res.stdout.decode("utf-8", "replace")
            classes = list(
                dict.fromkeys(
                    line.split()[0]
                    for line in out_text.splitlines()
                    if line.strip()
                )
            )
            if res.returncode == 0 and not classes:
                return raw_title, "", True
            if res.returncode == 1 and classes:
                return "***", f"隐私={','.join(classes)}", False
            return "***", "隐私=没有结论", False

        return _title_fn

    def _run_github_scan(
        self,
        *,
        project_key: str,
        coord_dir: Path,
        coord_dirs: Sequence[Path],
        checkout: Path,
        repo_slug: str,
        lead_pane: str | None,
        force_check: bool,
        now: float,
    ) -> int:
        s4_key = f"s4:{project_key}"
        s4_state = store.db.lead_wake_state_get(s4_key)
        last_checked = float((s4_state or {}).get("checked_at") or 0.0) if isinstance(s4_state, Mapping) else 0.0
        pending_raw = s4_state.get("pending") if isinstance(s4_state, Mapping) else None
        pending_alerts = [dict(x) for x in pending_raw if isinstance(x, Mapping)] if isinstance(pending_raw, list) else []
        if (
            not force_check
            and not pending_alerts
            and self._github_interval > 0
            and s4_state is not None
            and (now - last_checked) < self._github_interval
        ):
            return 0

        prev_seen = s4_state.get("seen") if isinstance(s4_state, Mapping) and "seen" in s4_state else None
        is_baseline = prev_seen is None
        if prev_seen is None:
            legacy_seen = _read_json_dict(coord_dir / "gate-seen.json")
            if legacy_seen:
                prev_seen = legacy_seen
                is_baseline = False

        try:
            res = self._github_recent_fn(
                repo=repo_slug or None,
                cwd=checkout,
                kind="issues",
                state="open",
                sort="updated",
                direction="desc",
                per_page=100,
                page=1,
            )
        except Exception as exc:
            LOG.info("lead-wake: GitHub 条件拉取失败（%s）", type(exc).__name__)
            return 0

        committed_seen = dict(prev_seen) if isinstance(prev_seen, Mapping) else {}
        if getattr(res, "not_modified", False):
            woken = 0
            next_pending: list[dict[str, Any]] = []
            for alert in pending_alerts:
                st = self._deliver_wake_status(
                    project_key=project_key,
                    lead_pane=lead_pane,
                    text=str(alert["text"]),
                    dedup_key=alert.get("dedup_key"),
                    kind=str(alert["kind"]),
                    issue=alert.get("issue"),
                    now=now,
                )
                if st == "sent":
                    woken += 1
                if st in ("sent", "deduped"):
                    if alert.get("record_in_seen", True) and alert.get("issue") is not None and isinstance(alert.get("seen_entry"), Mapping):
                        committed_seen[str(alert["issue"])] = dict(alert["seen_entry"])
                else:
                    next_pending.append(alert)
            state_out: dict[str, Any] = {"seen": committed_seen, "checked_at": now}
            if next_pending:
                state_out["pending"] = next_pending
            store.db.lead_wake_state_set(s4_key, state_out, now=now)
            return woken

        items = getattr(res, "items", ())
        title_fn = self._title_fn_for_project(coord_dirs, checkout)
        alerts, next_seen = domain.lead_wake.evaluate_github_changes(
            items,
            repo=repo_slug or project_key,
            project_key=project_key,
            prev_seen=prev_seen,
            baseline=is_baseline,
            title_fn=title_fn,
        )
        by_key: dict[str, dict[str, Any]] = {}
        order_keys: list[str] = []
        for alert in [*pending_alerts, *alerts]:
            dk = str(alert.get("dedup_key") or "")
            if dk not in by_key:
                order_keys.append(dk)
            by_key[dk] = dict(alert)

        woken = 0
        next_pending = []
        if is_baseline:
            committed_seen = next_seen
        else:
            committed_seen = dict(next_seen)
            for dk in order_keys:
                alert = by_key[dk]
                st = self._deliver_wake_status(
                    project_key=project_key,
                    lead_pane=lead_pane,
                    text=str(alert["text"]),
                    dedup_key=dk or None,
                    kind=str(alert["kind"]),
                    issue=alert.get("issue"),
                    now=now,
                )
                if st == "sent":
                    woken += 1
                if st in ("sent", "deduped"):
                    if alert.get("record_in_seen", True) and alert.get("issue") is not None and isinstance(alert.get("seen_entry"), Mapping):
                        committed_seen[str(alert["issue"])] = dict(alert["seen_entry"])
                else:
                    next_pending.append(alert)
                    if alert.get("issue") is not None:
                        iss_k = str(alert["issue"])
                        if isinstance(prev_seen, Mapping) and iss_k in prev_seen:
                            committed_seen[iss_k] = dict(prev_seen[iss_k]) if isinstance(prev_seen[iss_k], Mapping) else prev_seen[iss_k]
                        else:
                            committed_seen.pop(iss_k, None)

        state_out = {"seen": committed_seen, "checked_at": now}
        if next_pending:
            state_out["pending"] = next_pending
        store.db.lead_wake_state_set(s4_key, state_out, now=now)
        return woken

    def _running_processes(self) -> list[tuple[int, str]]:
        code, out, _ = self._run_cmd_fn(["ps", "-ax", "-o", "pid=,command="])
        if code != 0 or not out:
            return []
        procs: list[tuple[int, str]] = []
        for line in out.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2 and parts[0].isdigit():
                procs.append((int(parts[0]), parts[1]))
        return procs

    def _relay_alive(
        self,
        iss_num: int,
        state_pid: int | None,
        running_procs: Sequence[tuple[int, str]] = (),
        prefix: str = "",
    ) -> bool:
        if running_procs:
            if prefix:
                issue_pat = re.compile(
                    rf"(?:^|[\s/])relay\.py(?:\s.*)?(?:\s--issue(?:=|\s+){iss_num}(?:\s|$))"
                )
                prefix_pat = re.compile(rf"(?:^|\s)--prefix(?:=|\s+){re.escape(prefix)}(?:\s|$)")
                for _p_id, cmd in running_procs:
                    if issue_pat.search(cmd) and prefix_pat.search(cmd):
                        return True
            if isinstance(state_pid, int) and state_pid > 0:
                for p_id, cmd in running_procs:
                    if p_id == state_pid:
                        return "relay.py" in cmd
                if self._pid_alive_fn is not collect.relays.alive:
                    return bool(self._pid_alive_fn(state_pid))
            return False
        if state_pid is None or state_pid <= 0:
            return False
        return bool(self._pid_alive_fn(state_pid))

    def _gh_view_issue(self, iss_num: int, repo_slug: str, checkout: Path) -> dict[str, Any] | None:
        if callable(self._github_comments_fn):
            return self._github_comments_fn(iss_num, repo_slug, checkout)
        argv = ["issue", "view", str(iss_num), "--json", "state,comments"]
        if repo_slug:
            argv.extend(["--repo", repo_slug])
        res = self._github_call_fn(argv, cwd=checkout)
        if not res.ok:
            return None
        try:
            data = json.loads(res.stdout or "{}")
            return data if isinstance(data, dict) else None
        except ValueError:
            return None

    def _gh_view_pr(self, pr_num: int, repo_slug: str, checkout: Path) -> dict[str, Any] | None:
        argv = ["pr", "view", str(pr_num), "--json", "headRefOid,comments"]
        if repo_slug:
            argv.extend(["--repo", repo_slug])
        res = self._github_call_fn(argv, cwd=checkout)
        if not res.ok:
            return None
        try:
            data = json.loads(res.stdout or "{}")
            return data if isinstance(data, dict) else None
        except ValueError:
            return None

    def _issue_state(
        self,
        iss_num: int,
        repo_slug: str,
        checkout: Path,
        *,
        now: float | None = None,
    ) -> str | None:
        ts = float(self._clock() if now is None else now)
        cache_key = f"{repo_slug or checkout}:{iss_num}"
        cached = self._gh_issue_state_cache.get(cache_key)
        if cached and 0.0 <= (ts - cached[0]) < domain.lead_wake.GITHUB_RECHECK_SECONDS:
            return cached[1]
        data = self._gh_view_issue(iss_num, repo_slug, checkout)
        if not isinstance(data, Mapping):
            return None
        state = str(data.get("state") or "").strip().lower()
        if state in ("open", "closed"):
            self._gh_issue_state_cache[cache_key] = (ts, state)
        return state or None

    def _is_issue_closed(self, iss_num: int, repo_slug: str, checkout: Path, *, now: float | None = None) -> bool:
        return self._issue_state(iss_num, repo_slug, checkout, now=now) == "closed"

    def _unhandled_facts(
        self,
        iss_num: int,
        st: Mapping[str, Any],
        woken_at: float,
        repo_slug: str,
        checkout: Path,
        now: float,
    ) -> dict[str, Any] | None:
        cache_key = f"{repo_slug or checkout}:{iss_num}"
        cached = self._gh_issue_cache.get(cache_key)
        if cached and 0.0 <= (now - cached[0]) < domain.lead_wake.GITHUB_RECHECK_SECONDS:
            facts = cached[1]
            # Wait-woke comments might be cached, re-run judge cleanly if PR/issue data exists.
            issue_data = facts["issue_data"]
            pr_data = facts["pr_data"]
        else:
            issue_data = self._gh_view_issue(iss_num, repo_slug, checkout)
            if not isinstance(issue_data, Mapping):
                return None
            pr_num = st.get("pr") if isinstance(st.get("pr"), int) else None
            pr_data = self._gh_view_pr(pr_num, repo_slug, checkout) if pr_num else None
            self._gh_issue_cache[cache_key] = (now, {"issue_data": issue_data, "pr_data": pr_data})

        if str(issue_data.get("state") or "").strip().lower() == "closed":
            return {"lead": True}
        comments = [c for c in (issue_data.get("comments") or ()) if isinstance(c, Mapping)]
        pr_comments = [c for c in ((pr_data or {}).get("comments") or ()) if isinstance(c, Mapping)]
        pr_num = st.get("pr") if isinstance(st.get("pr"), int) else None
        head = str((pr_data or {}).get("headRefOid") or st.get("head") or "")
        return domain.lead_wake.judge_wake(
            st,
            comments,
            pr_comments,
            head,
            pr_num,
            woken_at,
            conclusion_order_fn=lambda ic, pc, h, ft, hi: domain.lead_wake.conclusion_order(
                ic, pc, h, ft, hi, comment_time_fn=github.comment_time
            ),
            conclusion_inputs_fn=lambda state, ic, pc: domain.lead_wake.conclusion_inputs(
                state, ic, pc, comment_time_fn=github.comment_time
            ),
            comment_time_fn=github.comment_time,
        )

    def _run_sync_passes(self, checkout: Path, now: float) -> list[tuple[str, str, str]]:
        home = self._sync_home if self._sync_home is not None else (Path.home() / ".ng-skill-sync")
        if not home.is_dir():
            return []
        sources_data = _read_json_dict(home / "sources.json")
        sources = sources_data.get("sources") if isinstance(sources_data.get("sources"), Mapping) else {}
        if not _repo_in_sources(sources, checkout):
            return []

        def _commit_in_repo(sha: str) -> bool:
            code, _, _ = self._run_cmd_fn(["git", "-C", str(checkout), "cat-file", "-e", f"{sha}^{{commit}}"])
            return code == 0

        def _is_ancestor(older: str, newer: str) -> bool:
            code, _, _ = self._run_cmd_fn(["git", "-C", str(checkout), "merge-base", "--is-ancestor", older, newer])
            return code == 0

        out: list[tuple[str, str, str]] = []
        out.extend(
            domain.lead_wake.evaluate_project_gates(
                sources,
                matches_checkout_fn=_matches_checkout_fn(checkout),
                commit_in_repo_fn=_commit_in_repo,
            )
        )

        user_home = home.parent if home.name == ".ng-skill-sync" else None
        if not _is_self_installed_lead(user_home, checkout, self._run_cmd_fn):
            code, rev_out, _ = self._run_cmd_fn(
                ["git", "-C", str(checkout), "rev-parse", "--verify", "--quiet", "origin/main^{commit}"]
            )
            origin_main = (rev_out or "").strip() if code == 0 else ""
            origin_ts: float | None = None
            if origin_main:
                ts_code, ts_out, _ = self._run_cmd_fn(["git", "-C", str(checkout), "log", "-1", "--format=%ct", origin_main])
                if ts_code == 0 and (ts_out or "").strip().isdigit():
                    origin_ts = float(int(ts_out.strip()))
            out.extend(
                domain.lead_wake.evaluate_background_sync(
                    full_gate_data=_read_json_dict(home / "full-gate.json"),
                    verified_data=_read_json_dict(home / "verified.json"),
                    origin_main=origin_main or None,
                    origin_main_ts=origin_ts,
                    commit_in_repo_fn=_commit_in_repo,
                    is_ancestor_fn=_is_ancestor,
                    now=now,
                )
            )
        return out

    def _run_load_alert(
        self,
        *,
        project_key: str,
        lead_pane: str,
        coord_dir: Path,
        checkout: Path | None,
        now: float,
    ) -> int:
        if callable(self._load_reader):
            load_vals, free_pct, queue_fn, top_fn = self._load_reader()
        else:
            load_vals, free_pct, queue_fn, top_fn = _default_load_reader(
                self._run_cmd_fn, self._checkq_script_fn, checkout
            )
        prev_state = store.db.lead_wake_state_get("machine:load_alert", {})
        alerts, next_state, changed = domain.lead_wake.evaluate_load_alert(
            prev_state,
            load=load_vals,
            free_pct=free_pct,
            queue_info_fn=queue_fn,
            top_procs_fn=top_fn,
            coord_dir=str(coord_dir),
            now=now,
        )
        woken = 0
        all_ok = True
        for target, kind, msg in alerts:
            text = domain.lead_wake.format_guard_wake_text(target, kind, msg)
            dkey = f"guard:machine:{target}:{int(now)}"
            st = self._deliver_wake_status(
                project_key=project_key,
                lead_pane=lead_pane,
                text=text,
                dedup_key=dkey,
                kind=kind,
                now=now,
            )
            if st == "sent":
                woken += 1
            elif st == "failed":
                all_ok = False
        if changed and (not alerts or all_ok):
            store.db.lead_wake_state_set("machine:load_alert", next_state, now=now)
        return woken


LeadWake = LeadWakeRunner
