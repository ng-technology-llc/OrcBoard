"""Proactive and manual context handover orchestration for hc lead-loop leads (#248)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import act.lead_wake
import act.outbox
import collect.transcript_locate
import collect.transcript_reader
from common import lead_paths
from common.names import is_lead_name
import domain.lead
import domain.screen
import lead_health
from orc.base import terminal
from orc.base.terminal import TerminalError
import readonly
import screen_dialog

LOG = logging.getLogger("server")

HANDOVER_CONTEXT_TOKENS = domain.screen.HANDOVER_CONTEXT_TOKENS
HANDOVER_IDLE_SECONDS = domain.screen.HANDOVER_IDLE_SECONDS
HANDOVER_SUPPRESSION_TTL_SECONDS = 300.0
HANDOVER_EXECUTION_TIMEOUT_SECONDS = 180.0
HANDOVER_MARKER_NAME = "handover-exit.json"
LEAD_LOOP_STATE_NAME = "lead-loop.json"
TERMINAL_RELAY_STEPS = frozenset({"merged", "closed", "cancelled", "canceled", "aborted"})
_RELAY_RE = re.compile(r"^relay-(\d+)\.json$")
_HERDR_PANE_RE = re.compile(r"^w\d+:p\d+$")


def _suppression_keys(project_key: str, coord_dir: Path | None) -> tuple[str, ...]:
    """Return distinct keys (`project_key` and checkout name if different) for handover suppression."""
    keys: list[str] = []
    if project_key:
        keys.append(str(project_key))
    if coord_dir is not None:
        checkout_name = coord_dir.parent.parent.name if coord_dir.parent.name in (".claude", ".scratch") else ""
        if checkout_name and checkout_name not in keys:
            keys.append(checkout_name)
    return tuple(keys)


def _begin_suppression(keys: Sequence[str], *, ttl_seconds: float, reason: str, now: float) -> None:
    for key in keys:
        if key:
            act.lead_wake.begin_handover_suppression(key, ttl_seconds=ttl_seconds, reason=reason, now=now)


def _end_suppression(keys: Sequence[str]) -> None:
    for key in keys:
        if key:
            act.lead_wake.end_handover_suppression(key)


def _any_suppressed(keys: Sequence[str], *, now: float) -> bool:
    return any(act.lead_wake.is_handover_suppressed(key, now=now) for key in keys if key)


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _handoff_state(coord_dir: Path | None) -> tuple[float | None, bool, str | None]:
    """Return `(mtime, nonempty, sha256)` for `<coord_dir>/HANDOFF.md`, or `(None, False, None)`."""
    if coord_dir is None:
        return None, False, None
    path = coord_dir / "HANDOFF.md"
    try:
        st = path.stat()
        raw = path.read_bytes()
    except OSError:
        return None, False, None
    nonempty = bool(raw.decode("utf-8", errors="replace").strip())
    return st.st_mtime, nonempty, hashlib.sha256(raw).hexdigest()


def _proc_pid_is_lead_loop(pid: int) -> bool:
    """Inspect local `/proc/<pid>` (or `ps`) ancestor chain up to 4 hops for `orcboard lead-loop` / `ORCBOARD_LEAD_LOOP=1`."""
    seen: set[int] = set()
    curr: int | None = pid
    for _ in range(4):
        if curr is None or curr <= 1 or curr in seen:
            break
        seen.add(curr)
        proc_dir = Path(f"/proc/{curr}")
        if proc_dir.is_dir():
            try:
                cmd = (proc_dir / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="replace")
                if "lead-loop" in cmd and "orcboard" in cmd:
                    return True
            except OSError:
                pass
            try:
                env_bytes = (proc_dir / "environ").read_bytes()
                if b"ORCBOARD_LEAD_LOOP=1" in env_bytes:
                    return True
            except OSError:
                pass
            try:
                status_text = (proc_dir / "status").read_text(encoding="utf-8", errors="replace")
                m = re.search(r"^PPid:\s*(\d+)", status_text, re.M)
                curr = int(m.group(1)) if m else None
                continue
            except (OSError, ValueError):
                break
        try:
            out = subprocess.run(
                ["ps", "-o", "args=", "-p", str(curr)],
                capture_output=True,
                text=True,
                timeout=1.0,
            )
            if out.returncode == 0 and "orcboard" in out.stdout and "lead-loop" in out.stdout:
                return True
        except Exception:
            pass
        break
    return False


def verify_hc_lead_loop(
    agent: Mapping[str, Any],
    *,
    coord_dir: Path | None = None,
    backend_fn=None,
    processes_fn=None,
    pid_inspector=None,
) -> tuple[bool, str]:
    """Dual-world safety check: verify pane backend is `hc` (never `herdr`) and managed by `orcboard lead-loop`."""
    pane = str(agent.get("pane_id") or "").strip()
    if not pane:
        return False, "missing_pane"

    agent_backend = str(agent.get("backend") or "").strip().lower()
    if agent_backend == "herdr" or _HERDR_PANE_RE.match(pane):
        return False, "herdr_legacy_pane"

    resolve_backend = backend_fn or terminal.backend
    try:
        detected = str(resolve_backend(pane) or "").strip().lower()
    except TerminalError:
        detected = agent_backend
    if detected == "herdr":
        return False, "herdr_legacy_pane"
    if detected != "hc":
        return False, f"unsupported_backend:{detected or 'unknown'}"

    # 1. Explicit agent metadata / labels / env
    labels = agent.get("labels") if isinstance(agent.get("labels"), Mapping) else {}
    env = agent.get("env") if isinstance(agent.get("env"), Mapping) else {}
    if labels.get("orc.lead_loop") == "1" or bool(agent.get("lead_loop")) or env.get("ORCBOARD_LEAD_LOOP") == "1":
        return True, "label"

    # 2. Active lead-loop runtime record written by `orcboard lead-loop`
    if coord_dir is not None:
        loop_state = _read_json_dict(coord_dir / LEAD_LOOP_STATE_NAME)
        if loop_state and loop_state.get("pane_id") == pane and loop_state.get("managed"):
            return True, "lead_loop_state"

    # 3. Terminal processes / process ancestry check
    proc_reader = processes_fn or terminal.processes
    pids_to_check: list[int] = []
    for key in ("pid", "foreground_pid"):
        raw = agent.get(key)
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            pids_to_check.append(raw)
    try:
        pinfo = proc_reader(pane)
    except (TerminalError, Exception):
        pinfo = None
    if pinfo is not None:
        for proc in getattr(pinfo, "foreground", ()) or ():
            argv = tuple(getattr(proc, "argv", ()) or ())
            joined = " ".join(str(a) for a in argv)
            if "lead-loop" in joined or ("orcboard" in joined and "lead" in joined and "loop" in joined):
                return True, "process_argv"
            proc_pid = getattr(proc, "pid", None)
            if isinstance(proc_pid, int) and proc_pid > 0 and proc_pid not in pids_to_check:
                pids_to_check.append(proc_pid)
        shell_pid = getattr(pinfo, "shell_pid", None)
        if isinstance(shell_pid, int) and shell_pid > 0 and shell_pid not in pids_to_check:
            pids_to_check.append(shell_pid)

    inspect_pid = pid_inspector or _proc_pid_is_lead_loop
    for pid in pids_to_check:
        try:
            if inspect_pid(pid):
                return True, "process_pid"
        except Exception:
            continue

    return False, "not_lead_loop"


def evaluate_batch_completion(
    prev_state: Mapping[str, Any] | None,
    coord_dir: Path | None,
    agents: Sequence[Mapping[str, Any]],
    *,
    now: float,
) -> tuple[bool, dict[str, Any]]:
    """Detect edge-triggered transition where all active relays/workers in a batch finished cleanly."""
    active_relays: dict[str, str] = {}
    finished_relays: dict[str, str] = {}
    unclean_relays: dict[str, str] = {}

    if coord_dir is not None and coord_dir.is_dir():
        for path in sorted(coord_dir.glob("relay-*.json")):
            m = _RELAY_RE.match(path.name)
            if not m:
                continue
            issue = m.group(1)
            data = _read_json_dict(path)
            if data is None:
                unclean_relays[issue] = "unreadable"
                continue
            step = str(data.get("step") or "").strip().lower()
            if step in ("merged", "closed"):
                finished_relays[issue] = step
            elif step in TERMINAL_RELAY_STEPS:
                finished_relays[issue] = step
            elif step in ("woken", "stopped", "failed", "error"):
                unclean_relays[issue] = step
            else:
                active_relays[issue] = step or "running"

    active_workers = [
        str(ag.get("pane_id") or ag.get("name") or "")
        for ag in agents
        if not is_lead_name(ag.get("name"))
        and bool(ag.get("worker") or ag.get("worker_issue"))
        and str(ag.get("agent_status") or "").lower() in ("working", "blocked")
    ]

    is_active = bool(active_relays or active_workers)
    prev = dict(prev_state) if isinstance(prev_state, Mapping) else {}
    was_active = bool(prev.get("was_active"))
    prev_tracked = set(prev.get("tracked") or ())
    tracked = set(active_relays) | prev_tracked | set(finished_relays)
    finished_sig = tuple(sorted(f"{k}:{v}" for k, v in finished_relays.items())) or tuple(sorted(prev_tracked))

    just_finished = False
    triggered_sig = prev.get("triggered_sig")
    deferred = bool(prev.get("deferred")) and not is_active and not unclean_relays
    if (
        was_active
        and not is_active
        and not unclean_relays
        and bool(prev_tracked or finished_relays)
        and finished_sig != triggered_sig
    ):
        just_finished = True
        deferred = False
        triggered_sig = finished_sig
    elif deferred:
        just_finished = True
        deferred = False

    next_state = {
        "was_active": is_active or bool(unclean_relays),
        "tracked": sorted(tracked) if (is_active or unclean_relays) else [],
        "triggered_sig": triggered_sig if not is_active else None,
        "deferred": deferred,
        "updated_at": float(now),
    }
    return just_finished, next_state


def _resolve_seat_script(coord_dir: Path | None) -> Path:
    """Resolve an absolute `seat.py` path from env override, project root, or board checkout."""
    project_root: Path | None = None
    if coord_dir is not None and str(coord_dir):
        cdir = Path(coord_dir).resolve()
        if cdir.parent.name in (".claude", ".scratch"):
            project_root = cdir.parent.parent

    if os.environ.get(lead_paths.ENV_SEAT_PY, "").strip():
        return lead_paths.seat_script_path(repo_dir=project_root).resolve()

    if project_root is not None:
        cand = lead_paths.seat_script_path(repo_dir=project_root)
        if cand.is_file():
            return cand.resolve()

    return lead_paths.seat_script_path().resolve()


def build_handover_prompt(
    reason: str,
    coord_dir: Path | None,
    *,
    seat_script: Path | None = None,
    tokens: int | None = None,
) -> str:
    """Build the pane instruction asking the lead to refresh HANDOFF.md, mark handover, and exit cleanly."""
    why_text = {
        "context_limit": f"当前上下文已达 {tokens or HANDOVER_CONTEXT_TOKENS:,} tokens 且连续闲置超过 30 分钟",
        "batch_done": "当前这一批工单已全部收尾",
        "manual": "Owner 或系统发起了立即交接请求",
    }.get(reason, f"触发交接（{reason}）")
    cdir = Path(coord_dir).resolve() if coord_dir is not None and str(coord_dir) else None
    coord_hint = ".claude/coord" if cdir and cdir.parent.name == ".claude" else ".scratch/coord"
    resolved_seat = seat_script if seat_script is not None else _resolve_seat_script(cdir)
    seat_cmd = f"python3 {shlex.quote(str(resolved_seat))}"
    return (
        f"【看板自动消息】上下文交接（{reason}）：{why_text}。"
        f"请先只更新 `{coord_hint}/HANDOFF.md` 里的「正在想：」和「下一步：」两行概括当前状态，"
        f"随后运行 `{seat_cmd} handover --reason {reason} --mark-only` 写入交接意向标记并结束本轮回复；"
        f"系统确认空闲后将自动递送 `/exit` 由 `orcboard lead-loop` 换新会话拉起 `/lead`。"
    )


class LeadHandover:
    """Evaluates and executes safe proactive & manual context handovers for hc lead-loop leads."""

    def __init__(
        self,
        poller=None,
        *,
        reader: collect.transcript_reader.Reader | None = None,
        locator: collect.transcript_locate.Locator | None = None,
        send_now_fn=None,
        read_screen_fn=None,
        processes_fn=None,
        backend_fn=None,
        pid_inspector=None,
        seat_script: Path | None = None,
        clock=time.time,
        context_threshold: int = HANDOVER_CONTEXT_TOKENS,
        idle_threshold: float = HANDOVER_IDLE_SECONDS,
        execution_timeout: float = HANDOVER_EXECUTION_TIMEOUT_SECONDS,
        suppression_ttl: float = HANDOVER_SUPPRESSION_TTL_SECONDS,
    ):
        self.poller = poller
        self._reader = reader or collect.transcript_reader.Reader()
        self._locator = locator or collect.transcript_locate.Locator()
        self._send_now_fn = send_now_fn or act.outbox.send_now
        self._read_screen_fn = read_screen_fn
        self._processes_fn = processes_fn
        self._backend_fn = backend_fn
        self._pid_inspector = pid_inspector
        self._seat_script = seat_script
        self._clock = clock
        self._context_threshold = int(context_threshold)
        self._idle_threshold = float(idle_threshold)
        self._execution_timeout = float(execution_timeout)
        self._suppression_ttl = float(suppression_ttl)
        self._lock = threading.RLock()
        self._pending: dict[str, dict[str, Any]] = {}
        self._batch_state: dict[str, dict[str, Any]] = {}
        self._herdr_notices: dict[str, dict[str, Any]] = {}

    def pending_state(self, project_key: str | None = None) -> dict[str, Any]:
        with self._lock:
            if project_key is not None:
                item = self._pending.get(project_key)
                return dict(item) if item else {}
            return {k: dict(v) for k, v in self._pending.items()}

    def herdr_notices(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self._herdr_notices.items()}

    def _safe_read_screen(self, pane: str) -> str | None:
        if callable(self._read_screen_fn):
            try:
                return self._read_screen_fn(pane)
            except Exception:
                return None
        try:
            return terminal.read(pane, source="visible", lines=40)
        except TerminalError:
            return None

    def _snapshot_poller(self) -> tuple[dict[str, Any] | None, dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any] | None]:
        poller = self.poller
        if poller is None:
            return None, {}, {}, {}, None
        lock = getattr(poller, "lock", None)
        if lock is not None:
            with lock:
                snap = getattr(poller, "snap", None)
                facts = dict(getattr(poller, "facts", None) or {})
                tracker = getattr(poller, "tracker", None)
                panes = {k: dict(v) for k, v in (getattr(tracker, "panes", None) or {}).items()}
                coord_dirs = {k: list(v) for k, v in (getattr(tracker, "coord_dirs", None) or {}).items()}
                board_data = getattr(poller, "board", None)
        else:
            snap = getattr(poller, "snap", None)
            facts = dict(getattr(poller, "facts", None) or {})
            tracker = getattr(poller, "tracker", None)
            panes = {k: dict(v) for k, v in (getattr(tracker, "panes", None) or {}).items()}
            coord_dirs = {k: list(v) for k, v in (getattr(tracker, "coord_dirs", None) or {}).items()}
            board_data = getattr(poller, "board", None)
        live_obj = getattr(poller, "live", None)
        live_map = None
        if live_obj is not None and hasattr(live_obj, "snapshot"):
            try:
                live_map = live_obj.snapshot()
            except Exception:
                live_map = None
        return snap, facts, panes, coord_dirs, (board_data if isinstance(board_data, Mapping) else {"_live": live_map})

    def _collect_projects(self, snap: Mapping[str, Any] | None, facts: Mapping[str, Any], coord_dirs: Mapping[str, Any]) -> list[dict[str, Any]]:
        if not isinstance(snap, Mapping):
            return []
        agents = [ag for ag in (snap.get("agents") or ()) if isinstance(ag, Mapping)]
        ws_map = {
            str(ws.get("workspace_id") or ws.get("id") or ""): ws
            for ws in (snap.get("workspaces") or ())
            if isinstance(ws, Mapping) and (ws.get("workspace_id") or ws.get("id"))
        }
        grouped: dict[str, list[Mapping[str, Any]]] = {}
        for ag in agents:
            wid = str(ag.get("workspace_id") or ag.get("workspace") or "")
            if wid:
                grouped.setdefault(wid, []).append(ag)

        all_cdirs: dict[str, list[str]] = {}
        for map_src in (coord_dirs, facts.get("coord_dirs") or {}):
            if isinstance(map_src, Mapping):
                for wid, dirs in map_src.items():
                    all_cdirs[str(wid)] = list(dirs or ())

        by_pane = {str(ag.get("pane_id") or ""): ag for ag in agents if ag.get("pane_id")}
        projects: list[dict[str, Any]] = []
        for wid, rows in grouped.items():
            ws = ws_map.get(wid) or {}
            project_key = str(ws.get("label") or wid)
            cdir = self._pick_coord_dir(wid, project_key, rows, all_cdirs)
            seat = None
            if cdir is not None and (cdir / "seat.json").is_file():
                parsed_seat, seat_err = lead_health.read_seat(cdir / "seat.json")
                if parsed_seat is not None and not seat_err:
                    seat = {"present": True, **parsed_seat}
            lead_row, _, _ = domain.lead.resolve_workspace_lead(rows, by_pane, seat)
            if lead_row is None:
                continue
            projects.append(
                {
                    "wid": wid,
                    "project_key": project_key,
                    "coord_dir": cdir,
                    "agents": rows,
                    "lead": lead_row,
                    "seat": seat,
                }
            )
        return projects

    @staticmethod
    def _pick_coord_dir(
        wid: str,
        project_key: str,
        rows: Sequence[Mapping[str, Any]],
        coord_dirs: Mapping[str, Sequence[str]],
    ) -> Path | None:
        for key in (wid, project_key):
            for raw in coord_dirs.get(key) or ():
                p = Path(raw)
                if p.is_dir():
                    return p
        for ag in rows:
            raw_cwd = ag.get("cwd") or ag.get("foreground_cwd") or ag.get("path")
            if not raw_cwd:
                continue
            base = Path(str(raw_cwd))
            for rel in (".claude/coord", ".scratch/coord"):
                cand = base / rel
                if cand.is_dir():
                    return cand
        return None

    def _inspect_lead(
        self,
        proj: Mapping[str, Any],
        *,
        panes_tracker: Mapping[str, Any],
        board_info: Mapping[str, Any] | None,
        now: float,
    ) -> dict[str, Any]:
        lead = proj["lead"]
        pane = str(lead.get("pane_id") or "")
        kind = str(lead.get("agent") or "claude")
        tracker_pane = panes_tracker.get(pane) if isinstance(panes_tracker.get(pane), Mapping) else {}
        screen_text = self._safe_read_screen(pane)

        context_used = tracker_pane.get("context_used")
        if context_used is None and isinstance(board_info, Mapping):
            for bp in board_info.get("projects") or ():
                if isinstance(bp, Mapping) and bp.get("id") in (proj["wid"], proj["project_key"]):
                    blead = bp.get("lead") or {}
                    context_used = blead.get("context_used")
                    break
        if context_used is None and screen_text:
            context_used = domain.screen.parse_context_used(kind, screen_text)

        tx_path = self._locator.find(lead)
        usage = self._reader.token_usage(tx_path, kind) if tx_path else None
        tx_tokens = (usage or {}).get("context_tokens")
        tokens = domain.screen.effective_context_tokens(context_used, transcript_tokens=tx_tokens)

        status = str(lead.get("agent_status") or "unknown").lower()
        live_map = (board_info or {}).get("_live") if isinstance(board_info, Mapping) else None
        if isinstance(live_map, Mapping) and isinstance(live_map.get(pane), Mapping):
            live_status = live_map[pane].get("status")
            if isinstance(live_status, str) and live_status:
                status = live_status.lower()

        idle_info = self._reader.idle_info(tx_path, kind, now=now) if tx_path else None
        tx_idle = (idle_info or {}).get("idle_seconds")
        pane_since = tracker_pane.get("since")
        pane_idle = (
            max(0.0, float(now) - float(pane_since))
            if isinstance(pane_since, (int, float)) and not isinstance(pane_since, bool) and status in ("idle", "done")
            else None
        )
        if tx_idle is not None and pane_idle is not None:
            idle_seconds = min(float(tx_idle), float(pane_idle))
        elif tx_idle is not None:
            idle_seconds = float(tx_idle)
        else:
            idle_seconds = pane_idle

        busy_reason = self._check_busy(
            status=status,
            idle_info=idle_info,
            tx_path=tx_path,
            kind=kind,
            screen_text=screen_text,
            lead=lead,
        )
        session = lead_health.session_of(lead) or ""
        return {
            "pane": pane,
            "kind": kind,
            "status": status,
            "session": session,
            "tokens": tokens,
            "idle_seconds": idle_seconds,
            "busy_reason": busy_reason,
            "over_context_limit": tokens is not None and tokens >= self._context_threshold,
            "idle_enough": idle_seconds is not None and idle_seconds >= self._idle_threshold,
        }

    def _check_busy(
        self,
        *,
        status: str,
        idle_info: Mapping[str, Any] | None,
        tx_path: Path | None,
        kind: str,
        screen_text: str | None,
        lead: Mapping[str, Any],
    ) -> str | None:
        if status == "blocked":
            return "blocked"
        if status == "working":
            return "working"
        if status not in ("idle", "done"):
            return f"status:{status}"
        if tx_path is not None and collect.transcript_reader.pending_tool(tx_path, kind):
            return "pending_tool"
        if idle_info and idle_info.get("working"):
            return "transcript_turn_open"
        if tx_path is not None:
            bg = self._reader.background(tx_path, kind) or {}
            if any(int(v or 0) > 0 for v in bg.values()):
                return "background_tasks"
        if lead.get("dialog"):
            return "dialog_open"
        if screen_text:
            if screen_dialog.parse(screen_text) is not None or domain.screen.parse_limit_dialog(kind, screen_text) is not None:
                return "dialog_open"
        return None

    def _send_now(self, project_key: str, pane: str, text: str, *, source: str, now: float) -> Any:
        if getattr(readonly, "ENABLED", False):
            raise TerminalError("只读实例不执行交接发送", kind="readonly")
        return self._send_now_fn(
            {
                "project": project_key,
                "pane": pane,
                "kind": "lead_wake",
                "text": text,
                "source": source,
            },
            now=now,
            poller=self.poller,
            reader=self._reader,
        )

    def _advance_pending(
        self,
        proj: Mapping[str, Any],
        state: Mapping[str, Any],
        *,
        now: float,
    ) -> dict[str, Any] | None:
        project_key = proj["project_key"]
        coord_dir: Path | None = proj["coord_dir"]
        supp_keys = _suppression_keys(project_key, coord_dir)
        with self._lock:
            pending = self._pending.get(project_key)
            if not pending:
                return None
            pending = dict(pending)

        pane = state["pane"]
        session = state["session"]
        marker_path = (coord_dir / HANDOVER_MARKER_NAME) if coord_dir is not None else None
        marker = lead_health.read_handover_marker(marker_path) if marker_path is not None else None

        # 1. Rotation completed if pane now reports a different live session ID (or marker consumed after exit_sent)
        if session and pending.get("session_id") and session != pending["session_id"]:
            _end_suppression(supp_keys)
            with self._lock:
                self._pending.pop(project_key, None)
            return {"action": "completed", "project": project_key, "pane": pane, "new_session": session}

        if pending.get("exit_sent") and marker is None and state["status"] in ("idle", "done"):
            if float(now) - float(pending["exit_sent"]) >= 2.0:
                _end_suppression(supp_keys)
                with self._lock:
                    self._pending.pop(project_key, None)
                return {"action": "completed", "project": project_key, "pane": pane}

        # 2. Check marker + non-empty HANDOFF.md + idle/done to safely deliver `/exit`
        cur_mtime, cur_nonempty, _ = _handoff_state(coord_dir)
        handoff_ready = cur_mtime is not None and cur_nonempty
        started_at = pending.get("started_at")
        req_epoch = marker.get("requested_epoch") if marker is not None else None
        exp_epoch = marker.get("expires_epoch") if marker is not None else None
        marker_valid = (
            marker is not None
            and marker.get("pane_id") == pane
            and req_epoch is not None
            and (started_at is None or float(req_epoch) >= float(started_at))
            and exp_epoch is not None
            and float(now) <= float(exp_epoch)
        )

        if marker_valid and handoff_ready and state["busy_reason"] is None and not pending.get("exit_sent"):
            ok, why = verify_hc_lead_loop(
                proj["lead"],
                coord_dir=coord_dir,
                backend_fn=self._backend_fn,
                processes_fn=self._processes_fn,
                pid_inspector=self._pid_inspector,
            )
            if not ok:
                _end_suppression(supp_keys)
                with self._lock:
                    self._pending.pop(project_key, None)
                return {"action": "aborted", "project": project_key, "pane": pane, "reason": why}
            try:
                self._send_now(project_key, pane, "/exit", source="handover:exit", now=float(now))
                with self._lock:
                    if project_key in self._pending:
                        self._pending[project_key]["exit_sent"] = float(now)
                return {"action": "exit_sent", "project": project_key, "pane": pane}
            except TerminalError as exc:
                LOG.warning("handover: 给 %s（%s）递送 /exit 失败：%s", project_key, pane, exc.kind)
                return {"action": "exit_failed", "project": project_key, "pane": pane, "error": exc.kind}

        # 3. Safe timeout cleanup: never force-kill if unready or marker missing
        elapsed = float(now) - float(pending.get("started_at") or now)
        if elapsed >= self._execution_timeout:
            if marker_path is not None and marker_path.is_file() and (
                marker is None or (marker.get("expires_epoch") is not None and float(now) > float(marker["expires_epoch"]))
            ):
                try:
                    marker_path.unlink(missing_ok=True)
                except OSError:
                    pass
            _end_suppression(supp_keys)
            with self._lock:
                self._pending.pop(project_key, None)
            return {"action": "timed_out", "project": project_key, "pane": pane}

        return None

    def _attempt_trigger(
        self,
        proj: Mapping[str, Any],
        state: Mapping[str, Any],
        *,
        reason: str,
        now: float,
        manual: bool,
    ) -> dict[str, Any]:
        project_key = proj["project_key"]
        coord_dir: Path | None = proj["coord_dir"]
        pane = state["pane"]
        supp_keys = _suppression_keys(project_key, coord_dir)

        ok, backend_reason = verify_hc_lead_loop(
            proj["lead"],
            coord_dir=coord_dir,
            backend_fn=self._backend_fn,
            processes_fn=self._processes_fn,
            pid_inspector=self._pid_inspector,
        )
        if not ok:
            if backend_reason == "herdr_legacy_pane":
                notice = {
                    "project": project_key,
                    "pane": pane,
                    "reason": reason,
                    "at": float(now),
                    "message": "检测到旧版 Herdr TUI 领队窗格：已禁止自动 /exit，请改用跨标签接班流程（TAKEOVER）。",
                }
                with self._lock:
                    self._herdr_notices[project_key] = notice
                return {"ok": False, "status": "herdr_protected", "project": project_key, "pane": pane, "reason": backend_reason}
            return {"ok": False, "status": "not_managed", "project": project_key, "pane": pane, "reason": backend_reason}

        if state["busy_reason"] is not None:
            return {"ok": False, "status": "busy", "project": project_key, "pane": pane, "reason": state["busy_reason"]}

        with self._lock:
            if project_key in self._pending or (not manual and _any_suppressed(supp_keys, now=float(now))):
                return {"ok": False, "status": "already_active", "project": project_key, "pane": pane}
            init_mtime, _init_nonempty, init_digest = _handoff_state(coord_dir)
            _begin_suppression(supp_keys, ttl_seconds=self._suppression_ttl, reason=f"handover:{reason}", now=float(now))

        prompt = build_handover_prompt(
            reason,
            coord_dir,
            seat_script=self._seat_script,
            tokens=state.get("tokens"),
        )
        try:
            self._send_now(project_key, pane, prompt, source=f"handover:{reason}", now=float(now))
        except TerminalError as exc:
            _end_suppression(supp_keys)
            return {"ok": False, "status": "send_failed", "project": project_key, "pane": pane, "error": exc.kind}

        with self._lock:
            self._pending[project_key] = {
                "pane": pane,
                "session_id": state["session"],
                "reason": reason,
                "coord_dir": str(coord_dir) if coord_dir is not None else None,
                "started_at": float(now),
                "initial_handoff_mtime": init_mtime,
                "initial_handoff_digest": init_digest,
                "exit_sent": None,
                "manual": bool(manual),
            }
        return {"ok": True, "status": "triggered", "project": project_key, "pane": pane, "reason": reason}

    def tick(self, *, now: float | None = None) -> dict[str, Any]:
        """Run one handover inspection & progression round across all managed projects."""
        ts = float(self._clock() if now is None else now)
        if getattr(readonly, "ENABLED", False):
            return {"skipped": "readonly", "triggered": [], "actions": []}

        snap, facts, panes_tracker, coord_dirs, board_info = self._snapshot_poller()
        projects = self._collect_projects(snap, facts, coord_dirs)
        results: dict[str, Any] = {"triggered": [], "actions": [], "notices": []}

        for proj in projects:
            project_key = proj["project_key"]
            coord_dir = proj["coord_dir"]
            state = self._inspect_lead(proj, panes_tracker=panes_tracker, board_info=board_info, now=ts)

            with self._lock:
                has_pending = project_key in self._pending
                prev_batch = self._batch_state.get(project_key)

            batch_done, next_batch = evaluate_batch_completion(prev_batch, coord_dir, proj["agents"], now=ts)
            with self._lock:
                self._batch_state[project_key] = next_batch

            if has_pending:
                act_res = self._advance_pending(proj, state, now=ts)
                if act_res:
                    results["actions"].append(act_res)
                continue

            reason: str | None = None
            if state["over_context_limit"] and state["idle_enough"]:
                reason = "context_limit"
            elif batch_done:
                reason = "batch_done"
            if reason is None:
                continue

            res = self._attempt_trigger(proj, state, reason=reason, now=ts, manual=False)
            if res.get("ok"):
                results["triggered"].append(res)
            elif res.get("status") == "herdr_protected":
                results["notices"].append(res)
            elif res.get("status") == "busy" and reason == "batch_done":
                with self._lock:
                    if project_key in self._batch_state:
                        self._batch_state[project_key]["deferred"] = True

        return results

    def request_handover(
        self,
        project: str,
        *,
        reason: str = "manual",
        now: float | None = None,
    ) -> dict[str, Any]:
        """Public manual immediate-handover entrypoint (reusable by diagnostic UI actions)."""
        ts = float(self._clock() if now is None else now)
        if getattr(readonly, "ENABLED", False):
            return {"ok": False, "status": "readonly", "project": project}

        snap, facts, panes_tracker, coord_dirs, board_info = self._snapshot_poller()
        projects = self._collect_projects(snap, facts, coord_dirs)
        target = next(
            (p for p in projects if p["project_key"] == project or p["wid"] == project),
            None,
        )
        if target is None:
            return {"ok": False, "status": "project_not_found", "project": project}

        state = self._inspect_lead(target, panes_tracker=panes_tracker, board_info=board_info, now=ts)
        with self._lock:
            if target["project_key"] in self._pending:
                act_res = self._advance_pending(target, state, now=ts)
                return {"ok": True, "status": "already_pending", "project": target["project_key"], "action": act_res}
        return self._attempt_trigger(target, state, reason=reason, now=ts, manual=True)
