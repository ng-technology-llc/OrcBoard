#!/usr/bin/env python3
"""Lead seat coordinator.

Checks, claims, and verifies seat ownership across workspaces and worktrees.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
import _product  # noqa: E402
from orc.base import terminal  # noqa: E402
import coordfile
import owed
import roles


SUCCESSOR_RETRY_COUNT = 2
SUCCESSOR_DEFAULT_TIMEOUT_SECONDS = 600.0
SUCCESSOR_DEFAULT_POLL_SECONDS = 15.0
HANDOVER_MARKER_NAME = "handover-exit.json"
HANDOVER_DEFAULT_TTL_SECONDS = 300.0
TERMINAL_LINE_PREFIXES = frozenset("\u23bf\u23fa\u25cf\u203a>\u2502\u276f")


def get_main_checkout() -> Path:
    cmd = ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        res = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            check=True,
        )
    common_dir = Path(res.stdout.strip())
    return common_dir.resolve().parent


def get_coord_dir(main_checkout: Path) -> Path:
    claude_coord = main_checkout / ".claude" / "coord"
    if claude_coord.is_dir():
        return claude_coord
    return main_checkout / ".scratch" / "coord"


def _resolve_coord_dir() -> Path:
    try:
        main_checkout = get_main_checkout()
    except Exception:
        main_checkout = Path.cwd()
    return get_coord_dir(main_checkout)


def handover_marker_path(coord_dir: Path | None = None) -> Path:
    return (coord_dir or _resolve_coord_dir()) / HANDOVER_MARKER_NAME


def _current_session_for_pane(caller_pane: str, coord_dir: Path | None = None) -> str:
    session = extract_session_value(get_herdr_agent(caller_pane))
    if session:
        return session
    seat_file = (coord_dir or _resolve_coord_dir()) / "seat.json"
    if seat_file.is_file():
        try:
            data = json.loads(seat_file.read_text(encoding="utf-8"))
        except Exception:
            data = None
        if isinstance(data, dict) and data.get("pane_id") == caller_pane:
            return extract_session_value(data) or ""
    return ""


def write_handover_marker(
    coord_dir: Path,
    caller_pane: str,
    *,
    session_id: str | None = None,
    reason: str = "handover",
    handoff_mtime: float | None = None,
    ttl: float = HANDOVER_DEFAULT_TTL_SECONDS,
    now: float | None = None,
) -> Path:
    """Atomically write `<coord-dir>/handover-exit.json` intent marker for lead-loop."""
    coord_dir.mkdir(parents=True, exist_ok=True)
    now_epoch = time.time() if now is None else float(now)
    payload: dict[str, object] = {
        "version": 1,
        "pane_id": caller_pane,
        "session_id": session_id or "",
        "reason": reason or "handover",
        "requested_at": datetime.fromtimestamp(now_epoch, timezone.utc).isoformat(),
        "requested_epoch": now_epoch,
        "expires_epoch": now_epoch + max(10.0, float(ttl)),
    }
    if handoff_mtime is not None:
        payload["handoff_mtime"] = float(handoff_mtime)
    marker = handover_marker_path(coord_dir)
    coordfile.write_atomic(marker, payload, prefix=".handover-exit-", ensure_ascii=True)
    return marker


def clear_handover_marker(coord_dir: Path | None = None) -> None:
    try:
        handover_marker_path(coord_dir).unlink(missing_ok=True)
    except OSError:
        pass


def get_repo_paths(main_checkout: Path) -> list[Path]:
    paths = [main_checkout.resolve()]
    try:
        res = subprocess.run(
            ["git", "-C", str(main_checkout), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            check=True,
        )
        for line in res.stdout.splitlines():
            if line.startswith("worktree "):
                wt_path = Path(line[len("worktree "):].strip()).resolve()
                if wt_path not in paths:
                    paths.append(wt_path)
    except Exception:
        pass
    return paths


def is_under_repo(agent_cwd_str: str, repo_paths: list[Path]) -> bool:
    if not agent_cwd_str:
        return False
    try:
        agent_path = Path(agent_cwd_str).resolve()
    except Exception:
        return False
    for r in repo_paths:
        try:
            if agent_path == r or agent_path.is_relative_to(r):
                return True
        except AttributeError:
            try:
                agent_path.relative_to(r)
                return True
            except ValueError:
                pass
    return False


def list_herdr_agents() -> list[dict] | None:
    try:
        snap = terminal.snapshot()
    except terminal.TerminalError:
        return None
    agents = snap.get("agents") if isinstance(snap, dict) else None
    if not isinstance(agents, list):
        return None
    return [agent for agent in agents if isinstance(agent, dict)]


def get_herdr_agents() -> list[dict]:
    return list_herdr_agents() or []


def get_herdr_agent(target: str) -> dict | None:
    if not target:
        return None
    agents = list_herdr_agents()
    if not agents:
        return None
    matches = [
        agent
        for agent in agents
        if agent.get("pane_id") == target or agent.get("name") == target
    ]
    return matches[0] if len(matches) == 1 else None


def extract_session_value(agent_data: dict | None) -> str | None:
    if not agent_data:
        return None
    session = agent_data.get("agent_session")
    if isinstance(session, dict):
        val = session.get("value")
        return str(val) if val is not None else None
    elif isinstance(session, str):
        return session
    return None


def cmd_check() -> int:
    main_checkout = get_main_checkout()
    coord_dir = get_coord_dir(main_checkout)
    seat_file = coord_dir / "seat.json"
    caller_pane = (terminal.current_ref() or "").strip()

    # 1. If seat.json exists and pane is alive with matching agent_session -> taken.
    # Exempt caller_pane == recorded_pane: a single pane hosts at most one live
    # session at a time, so an in-place restart (such as lead-loop pre-syncing
    # seat.json to the new session before launching `/lead`) is safe here.
    if seat_file.is_file():
        try:
            seat_data = json.loads(seat_file.read_text(encoding="utf-8"))
        except Exception:
            seat_data = {}
        recorded_pane = seat_data.get("pane_id")
        recorded_session = seat_data.get("agent_session")
        if isinstance(recorded_session, dict):
            recorded_session = recorded_session.get("value")
        if recorded_pane:
            agent = get_herdr_agent(recorded_pane)
            if agent:
                current_session = extract_session_value(agent)
                if (
                    recorded_session
                    and current_session
                    and recorded_session == current_session
                    and not (caller_pane and recorded_pane == caller_pane)
                ):
                    workspace_id = agent.get("workspace_id") or seat_data.get("workspace_id", "unknown")
                    name = agent.get("name") or "unnamed"
                    print(f"taken: {recorded_pane} {workspace_id} {name}")
                    return 1

    # 2. Otherwise scan herdr agent list across all workspaces
    agents = get_herdr_agents()
    repo_paths = get_repo_paths(main_checkout)

    possible_lines: list[str] = []
    for ag in agents:
        pane_id = ag.get("pane_id", "").strip()
        if caller_pane and pane_id == caller_pane:
            continue
        cwd = ag.get("cwd") or ag.get("foreground_cwd") or ""
        if not is_under_repo(cwd, repo_paths):
            continue

        name = ag.get("name") or ""
        is_lead_name = name.startswith("lead-")

        title = (
            ag.get("terminal_title_stripped")
            or ag.get("terminal_title")
            or ag.get("title")
            or ""
        ).replace("\r", " ").replace("\n", " ").strip()
        is_lead_title = "lead" in title.lower()

        if is_lead_name or is_lead_title:
            workspace_id = ag.get("workspace_id", "")
            name_str = name if name else "unnamed"
            if title:
                possible_lines.append(f"possible: {pane_id} {workspace_id} {name_str} {title}")
            else:
                possible_lines.append(f"possible: {pane_id} {workspace_id} {name_str}")

    if possible_lines:
        for line in possible_lines:
            print(line)
        return 1

    print("free")
    return 0


def cmd_claim() -> int:
    caller_pane = (terminal.current_ref() or "").strip()
    if not caller_pane:
        sys.stderr.write("missing: HERDR_PANE_ID environment variable\n")
        return 1

    caller_agent = get_herdr_agent(caller_pane)
    caller_session = extract_session_value(caller_agent)
    caller_workspace = ""
    if caller_agent:
        caller_workspace = caller_agent.get("workspace_id", "")
    if not caller_workspace:
        caller_workspace = (terminal.current_place() or "").strip()

    main_checkout = get_main_checkout()
    coord_dir = get_coord_dir(main_checkout)
    coord_dir.mkdir(parents=True, exist_ok=True)
    seat_file = coord_dir / "seat.json"

    seat_data = {
        "pane_id": caller_pane,
        "workspace_id": caller_workspace,
        "agent_session": caller_session,
        "claimed_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        coordfile.write_atomic(seat_file, seat_data, prefix=".seat-", ensure_ascii=True)
    except coordfile.UsageError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    print(f"claimed: {caller_pane}")
    pin_workspace_label(caller_workspace, main_checkout)
    return 0


def lead_name_from_label(label: str | None) -> str | None:
    """The lead's Herdr agent name for a workspace label (SKILL.md step 1)."""
    if not label:
        return None
    slug = re.sub(r"[^a-z0-9_-]+", "-", label.strip().lower())
    return ("lead-" + slug)[:32]


def rename_agent(pane: str, name: str) -> tuple[bool, str]:
    try:
        terminal.set_alias(pane, name)
    except terminal.TerminalError as err:
        if err.kind == "unsupported":
            return True, "unsupported"
        return False, str(err)
    return True, ""


def restore_lead_name(caller_pane: str, caller_agent: dict | None) -> None:
    """Put the lead's own Herdr name back after a restart clears it.

    Reports on stderr so stdout keeps the `mine` contract unchanged, and never
    touches a pane other than the caller's own.
    """
    if not caller_pane:
        return
    current = (caller_agent or {}).get("name")
    if isinstance(current, str) and current.startswith("lead-"):
        return
    workspace_id = (caller_agent or {}).get("workspace_id") or (
        terminal.current_place() or ""
    ).strip()
    label = get_workspace_label(workspace_id) if workspace_id else None
    name = lead_name_from_label(label)
    if not name:
        sys.stderr.write("rename-failed: cannot read workspace label\n")
        return
    success, err = rename_agent(caller_pane, name)
    if err == "unsupported":
        return
    if success:
        sys.stderr.write(f"renamed: {name}\n")
    else:
        detail = f" {err}" if err else " rename refused"
        sys.stderr.write(f"rename-failed:{detail}\n")


def _print_owed_lines(coord_dir: Path) -> None:
    try:
        for line in owed.overdue_lines(coord_dir, reconcile=True):
            print(line)
    except Exception as exc:
        msg = str(exc).splitlines()[0] if str(exc).splitlines() else repr(exc)
        sys.stderr.write(f"owed: {msg}\n")


def cmd_mine() -> int:
    caller_pane = (terminal.current_ref() or "").strip()
    caller_agent = get_herdr_agent(caller_pane) if caller_pane else None
    caller_session = extract_session_value(caller_agent)

    main_checkout = get_main_checkout()
    coord_dir = get_coord_dir(main_checkout)
    seat_file = coord_dir / "seat.json"

    if not seat_file.is_file():
        print("lost: none")
        _print_owed_lines(coord_dir)
        return 1

    try:
        seat_data = json.loads(seat_file.read_text(encoding="utf-8"))
    except Exception:
        print("lost: none")
        _print_owed_lines(coord_dir)
        return 1

    recorded_pane = seat_data.get("pane_id", "")
    recorded_session = seat_data.get("agent_session")
    if isinstance(recorded_session, dict):
        recorded_session = recorded_session.get("value")

    if (
        caller_pane
        and recorded_pane == caller_pane
        and caller_session == recorded_session
    ):
        print("mine")
        restore_lead_name(caller_pane, caller_agent)
        _print_owed_lines(coord_dir)
        return 0

    target_pane = recorded_pane if recorded_pane else "none"
    print(f"lost: {target_pane}")
    _print_owed_lines(coord_dir)
    return 1


def read_visible_pane(pane: str, output_format: str | None = None) -> list[str] | None:
    try:
        text = terminal.read(pane, source="visible", fmt=output_format or None)
    except terminal.TerminalError as err:
        if output_format == "ansi" and err.kind == "unsupported":
            return read_visible_pane(pane, None)
        return None
    return text.splitlines()


def read_pane_output(
    pane: str, source: str, *, lines: int | None = None
) -> list[str] | None:
    try:
        text = terminal.read(pane, source=source, lines=lines)
    except terminal.TerminalError:
        return None
    return text.splitlines()


def display_line(line: str) -> str:
    """Drop known terminal decoration while preserving the message itself."""
    displayed = line.lstrip()
    while displayed and displayed[0] in TERMINAL_LINE_PREFIXES:
        displayed = displayed[1:].lstrip()
    if displayed.startswith("\u2022 "):
        displayed = displayed[2:].lstrip()
    return displayed.rstrip()


def successor_takeover_seen(caller_pane: str) -> bool:
    lines = read_pane_output(caller_pane, "recent-unwrapped", lines=200)
    if lines is None:
        return False
    return any(display_line(line).startswith("TAKEOVER ") for line in lines)


def successor_preflight_failure(pane: str) -> str | None:
    lines = read_pane_output(pane, "visible")
    if lines is None:
        return None
    for line in lines:
        if 'echo "missing:' in line.lower():
            continue
        displayed = display_line(line)
        if displayed.startswith("missing:"):
            return displayed
    return None


def positive_seconds_env(name: str, default: float) -> float:
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def successor_name(index: int) -> str:
    return "lead-next" if index == 0 else f"lead-next{index + 1}"


def next_successor_name(existing: set[str] | None = None) -> str:
    if existing is None:
        existing = {
            str(agent.get("name") or "")
            for agent in get_herdr_agents()
            if agent.get("name")
        }
        # 开窗口前底座按终端名字查重，没有 AI 的窗格名字就是标签页名（#145）。
        try:
            existing.update(term.name for term in terminal.list_terms())
        except terminal.TerminalError:
            pass
    for index in range(1000):
        name = successor_name(index)
        if name not in existing:
            return name
    return successor_name(0)


def open_successor_pane(
    cwd: str, label: str | None = None
) -> tuple[str | None, str | None]:
    if not label:
        label = next_successor_name()
    try:
        guard_env = roles.privacy_guard_env(coordfile.default_coord_dir(Path(cwd)))
        info = terminal.launch(
            terminal.LaunchSpec(
                name=label,
                place=terminal.Place(),
                cwd=Path(cwd),
                argv=None,
                env=guard_env,
            )
        )
    except roles.PrivacyGuardError as error:
        return None, str(error)
    except (terminal.TerminalError, OSError):
        return None, "herdr tab create"
    return info.ref, None


def successor_model_args() -> list[str]:
    try:
        table, _ = roles.valid_table(roles.DEFAULT_TABLE)
        model, effort, _ = roles.lead_claude_session_values(table)
    except roles.TableError:
        return []
    return ["--model", model, "--effort", effort]


def start_successor_agent(
    pane: str, candidate_name: str | None = None
) -> tuple[str | None, str | None]:
    existing = {
        str(agent.get("name") or "")
        for agent in get_herdr_agents()
        if agent.get("name")
    }
    start_index = 0
    if candidate_name:
        for idx in range(1000):
            if successor_name(idx) == candidate_name:
                start_index = idx
                break
    for index in range(start_index, 1000):
        name = successor_name(index)
        if name in existing:
            continue
        try:
            terminal.start_agent(
                pane, name=name, kind="claude", argv=successor_model_args()
            )
        except terminal.TerminalError as error:
            if error.code == "agent_name_taken":
                existing.add(name)
                continue
            return None, "herdr agent start"
        return name, None
    return None, "herdr agent start"


def wait_for_successor(caller_pane: str, successor_pane: str) -> tuple[bool, str | None]:
    timeout = positive_seconds_env(
        "LEAD_SUCCESSOR_TIMEOUT_SECONDS", SUCCESSOR_DEFAULT_TIMEOUT_SECONDS
    )
    poll = positive_seconds_env(
        "LEAD_SUCCESSOR_POLL_SECONDS", SUCCESSOR_DEFAULT_POLL_SECONDS
    )
    started = time.monotonic()
    while True:
        remaining = timeout - (time.monotonic() - started)
        if remaining <= 0:
            return False, "timeout"
        time.sleep(min(poll, remaining))
        if successor_takeover_seen(caller_pane):
            return True, None
        missing = successor_preflight_failure(successor_pane)
        if missing:
            return False, missing


def run_successor_attempt(caller_pane: str) -> tuple[str | None, str | None]:
    name = next_successor_name()
    successor_pane, failure = open_successor_pane(os.getcwd(), name)
    if failure:
        return None, failure

    name, failure = start_successor_agent(successor_pane, name)
    if failure:
        close_pane(successor_pane)
        return successor_pane, failure

    try:
        terminal.send(name, f"/lead succeed {caller_pane}")
    except terminal.TerminalError:
        close_pane(successor_pane)
        return successor_pane, "herdr agent prompt"

    connected, failure = wait_for_successor(caller_pane, successor_pane)
    if connected:
        return successor_pane, None
    close_pane(successor_pane)
    return successor_pane, failure or "timeout"


def run_in_place_successor(
    caller_pane: str, *, reason: str = "successor"
) -> tuple[bool, str | None]:
    timeout = positive_seconds_env(
        "LEAD_SUCCESSOR_TIMEOUT_SECONDS", SUCCESSOR_DEFAULT_TIMEOUT_SECONDS
    )
    marked_dir: Path | None = None
    try:
        backend = terminal.backend(caller_pane)
    except terminal.TerminalError:
        backend = ""
    if backend == "hc":
        try:
            cdir = _resolve_coord_dir()
            if cdir.parent.parent.is_dir():
                write_handover_marker(
                    cdir,
                    caller_pane,
                    session_id=_current_session_for_pane(caller_pane, cdir),
                    reason=reason,
                    ttl=max(HANDOVER_DEFAULT_TTL_SECONDS, timeout + 60.0),
                )
                marked_dir = cdir
        except Exception:
            marked_dir = None
    try:
        status = terminal.wait_status(
            caller_pane, until=("idle", "done"), timeout=timeout
        )
    except terminal.TerminalError as err:
        if marked_dir is not None:
            clear_handover_marker(marked_dir)
        return False, str(err) or "wait failed"
    if status not in ("idle", "done"):
        if marked_dir is not None:
            clear_handover_marker(marked_dir)
        return False, "timeout"
    try:
        terminal.send(caller_pane, "/exit")
    except terminal.TerminalError as err:
        if marked_dir is not None:
            clear_handover_marker(marked_dir)
        return False, str(err) or "send exit"
    return True, None


def cmd_handover(
    reason: str = "handover",
    *,
    mark_only: bool = False,
    clear: bool = False,
    allow_missing_handoff: bool = False,
    timeout: float | None = None,
    ttl: float = HANDOVER_DEFAULT_TTL_SECONDS,
) -> int:
    coord_dir = _resolve_coord_dir()
    if clear:
        clear_handover_marker(coord_dir)
        print("cleared: handover-exit")
        return 0

    caller_pane = (terminal.current_ref() or "").strip()
    if not caller_pane:
        print("missing: HERDR_PANE_ID")
        return 1

    try:
        backend = terminal.backend(caller_pane)
    except terminal.TerminalError:
        backend = ""
    if backend != "hc" or os.environ.get("ORCBOARD_LEAD_LOOP") != "1":
        print("refused: in-place handover requires hc with ORCBOARD_LEAD_LOOP=1")
        return 1

    handoff_mtime: float | None = None
    handoff_file = coord_dir / "HANDOFF.md"
    if not allow_missing_handoff:
        if not handoff_file.is_file():
            print("failed: handover missing HANDOFF.md")
            return 1
        try:
            content = handoff_file.read_text(encoding="utf-8").strip()
            handoff_mtime = handoff_file.stat().st_mtime
        except OSError as err:
            print(f"failed: handover read HANDOFF.md: {err}")
            return 1
        if not content:
            print("failed: handover empty HANDOFF.md")
            return 1
    elif handoff_file.is_file():
        try:
            handoff_mtime = handoff_file.stat().st_mtime
        except OSError:
            handoff_mtime = None

    wait_timeout = (
        float(timeout)
        if timeout is not None and timeout > 0
        else positive_seconds_env(
            "LEAD_SUCCESSOR_TIMEOUT_SECONDS", SUCCESSOR_DEFAULT_TIMEOUT_SECONDS
        )
    )
    eff_ttl = max(float(ttl), wait_timeout + 60.0) if not mark_only else float(ttl)
    try:
        marker = write_handover_marker(
            coord_dir,
            caller_pane,
            session_id=_current_session_for_pane(caller_pane, coord_dir),
            reason=reason,
            handoff_mtime=handoff_mtime,
            ttl=eff_ttl,
        )
    except Exception as exc:
        print(f"failed: handover marker: {exc}")
        return 1

    if mark_only:
        print(f"marked: {caller_pane} {marker}")
        return 0

    try:
        status = terminal.wait_status(
            caller_pane, until=("idle", "done"), timeout=wait_timeout
        )
    except terminal.TerminalError as err:
        clear_handover_marker(coord_dir)
        print(f"failed: handover {str(err) or 'wait failed'}")
        return 1
    if status not in ("idle", "done"):
        clear_handover_marker(coord_dir)
        print("failed: handover timeout")
        return 1
    try:
        terminal.send(caller_pane, "/exit")
    except terminal.TerminalError as err:
        clear_handover_marker(coord_dir)
        print(f"failed: handover {str(err) or 'send exit'}")
        return 1
    print(f"ok: handover {caller_pane}")
    return 0


def cmd_successor() -> int:
    caller_pane = (terminal.current_ref() or "").strip()
    if not caller_pane:
        print("missing: HERDR_PANE_ID")
        return 1

    if os.environ.get("ORCBOARD_LEAD_LOOP") == "1":
        ok, failure = run_in_place_successor(caller_pane)
        if ok:
            print(f"ok: in-place {caller_pane}")
            return 0
        print(f"failed: successor {failure or 'unknown'}")
        return 1

    failure = "unknown"
    for _ in range(SUCCESSOR_RETRY_COUNT):
        successor_pane, failure = run_successor_attempt(caller_pane)
        if successor_pane and failure is None:
            print(f"ok: successor {successor_pane}")
            return 0
    print(f"failed: successor {failure}")
    return 1


def _is_lead_loop_argv(argv: object) -> bool:
    """Return True when *argv* before ``--`` invokes ``orcboard lead-loop`` directly or via Python."""
    if not isinstance(argv, (list, tuple)) or len(argv) < 2:
        return False
    head: list[str] = []
    for item in argv:
        text = str(item)
        if text == "--":
            break
        head.append(text)
    if len(head) < 2:
        return False
    cmd0 = os.path.basename(head[0])
    if cmd0 == "orcboard" and head[1] == "lead-loop":
        return True
    if cmd0.lower().startswith("python"):
        for idx in range(1, len(head) - 1):
            if os.path.basename(head[idx]) == "orcboard" and head[idx + 1] == "lead-loop":
                return True
    return False


def _proc_host_tag(argv: object, argv0_hint: str = "") -> str | None:
    """Return host tag (``claude``, ``codex``, or ``lead-loop``) for a process."""
    argv0 = os.path.basename(str(argv[0])) if isinstance(argv, (list, tuple)) and argv else ""
    if not argv0 and argv0_hint:
        argv0 = os.path.basename(str(argv0_hint))
    if argv0 in {"claude", "codex"}:
        return argv0
    if _is_lead_loop_argv(argv):
        return "lead-loop"
    return None


def _foreground_host_proc(
    foreground: tuple[terminal.Proc, ...],
) -> tuple[str | None, int | None]:
    for proc in foreground:
        tag = _proc_host_tag(proc.argv)
        if tag is not None:
            pid = (
                proc.pid
                if isinstance(proc.pid, int) and not isinstance(proc.pid, bool) and proc.pid > 0
                else None
            )
            return tag, pid
    return None, None


def foreground_agent_host(process_info: object) -> str | None:
    if isinstance(process_info, terminal.ProcInfo):
        host, _ = _foreground_host_proc(process_info.foreground)
        return "claude" if host == "lead-loop" else host
    if not isinstance(process_info, dict):
        return None
    fg_procs = process_info.get("foreground_processes", [])
    if not isinstance(fg_procs, list):
        return None
    for proc in fg_procs:
        if not isinstance(proc, dict):
            continue
        tag = _proc_host_tag(proc.get("argv") or [], str(proc.get("argv0") or ""))
        if tag is not None:
            return "claude" if tag == "lead-loop" else tag
    return None


def is_benign_background_child(host: str, command: str) -> bool:
    if host == "claude":
        return os.path.basename(command) == "caffeinate"
    if host == "codex":
        path = Path(command)
        if path.name == "SkyComputerUseClient":
            return True
        return (
            path.name in {"node", "node_repl"}
            and len(path.parts) >= 3
            and path.parts[-2] == "bin"
            and path.parts[-3] == "cua_node"
        )
    return False


def _has_active_background_child(
    host: str,
    host_pid: int,
    children_by_ppid: dict[int, list[tuple[int, str]]],
) -> bool:
    """Return True if *host_pid* has non-benign descendants (allowing 1 hosted claude under lead-loop)."""
    if host != "lead-loop":
        return any(
            not is_benign_background_child(host, command)
            for _pid, command in children_by_ppid.get(host_pid, ())
        )
    claude_pids: list[int] = []
    for child_pid, command in children_by_ppid.get(host_pid, ()):
        if os.path.basename(command) == "claude":
            claude_pids.append(child_pid)
        elif not is_benign_background_child("claude", command):
            return True
    if len(claude_pids) > 1:
        return True
    for claude_pid in claude_pids:
        for _grand_pid, command in children_by_ppid.get(claude_pid, ()):
            if not is_benign_background_child("claude", command):
                return True
    return False


def background_failure(pane: str, visible_lines: list[str]) -> str | None:
    """Return ``background`` unless no background task can be confirmed."""
    try:
        pinfo = terminal.processes(pane)
    except terminal.TerminalError:
        pinfo = None

    bg_process_check_ok = False
    if pinfo is not None:
        host, host_pid = _foreground_host_proc(pinfo.foreground)
        if host_pid is not None and host is not None:
            try:
                ps_res = subprocess.run(
                    ["ps", "-ax", "-o", "pid=,ppid=,comm="],
                    capture_output=True,
                    text=True,
                )
            except OSError:
                ps_res = None
            if ps_res is not None and ps_res.returncode == 0:
                children_by_ppid: dict[int, list[tuple[int, str]]] = {}
                for ps_line in ps_res.stdout.splitlines():
                    parts = ps_line.strip().split(None, 2)
                    if len(parts) >= 3:
                        try:
                            pid = int(parts[0])
                            ppid = int(parts[1])
                        except ValueError:
                            continue
                        command = parts[2].strip()
                        children_by_ppid.setdefault(ppid, []).append((pid, command))
                if _has_active_background_child(host, host_pid, children_by_ppid):
                    return "background"
                bg_process_check_ok = True

    if not bg_process_check_ok:
        return "background"

    last_sep_idx = -1
    for i, line in enumerate(visible_lines):
        if line.strip() and all(ch == "\u2500" for ch in line.strip()):
            last_sep_idx = i
    if last_sep_idx >= 0:
        for status_line in visible_lines[last_sep_idx + 1:]:
            if re.search(r"\b\d+ shells?\b", status_line):
                return "background"
    return None


SGR_RE = re.compile(r"\x1b\[([0-9;]*)m")
ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\)|[@-_])"
)
GRAY_256_INDICES = {8, *range(232, 251)}
GRAY_MAX_CHANNEL = 200


def strip_ansi(value: str) -> str:
    return ANSI_ESCAPE_RE.sub("", value)


def apply_sgr(params: str, dim: bool, gray: bool) -> tuple[bool, bool]:
    values = [int(value) if value else 0 for value in params.split(";")]
    index = 0
    while index < len(values):
        value = values[index]
        if value == 0:
            dim = False
            gray = False
        elif value == 2:
            dim = True
        elif value == 22:
            dim = False
        elif value == 39:
            gray = False
        elif value in {38, 48, 58}:
            if index + 2 < len(values) and values[index + 1] == 5:
                if value == 38:
                    gray = values[index + 2] in GRAY_256_INDICES
                index += 2
            elif index + 4 < len(values) and values[index + 1] == 2:
                if value == 38:
                    red, green, blue = values[index + 2:index + 5]
                    gray = (
                        red == green == blue
                        and red <= GRAY_MAX_CHANNEL
                    )
                index += 4
            elif value == 38:
                gray = False
        elif 30 <= value <= 37 or 90 <= value <= 97:
            gray = value == 90
        index += 1
    return dim, gray


def strip_suggestion_text(line: str) -> str:
    """Remove dim and grayscale ANSI spans from one input-box line."""
    pieces: list[str] = []
    position = 0
    dim = False
    gray = False
    for match in SGR_RE.finditer(line):
        if not dim and not gray:
            pieces.append(line[position:match.start()])
        dim, gray = apply_sgr(match.group(1), dim, gray)
        position = match.end()
    if not dim and not gray:
        pieces.append(line[position:])
    return strip_ansi("".join(pieces))


def input_failure(pane: str, plain_visible_lines: list[str]) -> str | None:
    """Return ``input`` unless the visible input box is empty.

    Claude Code suggestions are dim or gray ANSI text in an otherwise empty
    input box. If the ANSI read fails, use the already-read plain screen and
    retain the old conservative check.
    """
    agent = get_herdr_agent(pane)
    host = None
    if agent and isinstance(agent.get("agent"), str):
        host = agent["agent"]
    if host not in {"claude", "codex"}:
        try:
            host = foreground_agent_host(terminal.processes(pane))
        except terminal.TerminalError:
            host = None
    if host == "codex":
        plain_visible_lines = [strip_ansi(line) for line in plain_visible_lines]
        last_prompt = -1
        for index, line in enumerate(plain_visible_lines):
            if line.lstrip().startswith("\u203a"):
                last_prompt = index
        if last_prompt < 0:
            return "input"
        first = plain_visible_lines[last_prompt].lstrip()[1:].strip()
        if first and first.casefold() != "ask codex to do anything":
            return "input"
        return None

    ansi_lines = read_visible_pane(pane, "ansi")
    use_ansi = ansi_lines is not None
    visible_lines = ansi_lines if use_ansi else plain_visible_lines
    plain_lines = [strip_ansi(line) for line in visible_lines]
    sep_indices = [
        i for i, line in enumerate(plain_lines)
        if line.strip() and all(ch == "\u2500" for ch in line.strip())
    ]
    if len(sep_indices) < 2:
        return "input"
    last_two = sep_indices[-2:]
    for index in range(last_two[0] + 1, last_two[1]):
        line = (
            strip_suggestion_text(visible_lines[index])
            if use_ansi
            else plain_lines[index]
        )
        cleaned = line.replace("\u276f", "").replace(">", "").strip()
        if cleaned:
            return "input"
    return None


def close_pane(pane: str) -> bool:
    try:
        return terminal.close(pane)
    except terminal.TerminalError:
        return False


def get_workspace_label(workspace_id: str) -> str | None:
    if not workspace_id:
        return None
    try:
        return terminal.place_name(workspace_id)
    except terminal.TerminalError:
        return None


def rename_workspace(workspace_id: str, label: str) -> tuple[bool, str]:
    try:
        terminal.rename_place(workspace_id, label)
    except terminal.TerminalError as err:
        if err.kind == "unsupported":
            return True, "unsupported"
        return False, str(err)
    return True, ""


def restore_workspace_label_if_changed(
    workspace_id: str, orig_label: str | None
) -> None:
    if not workspace_id or not orig_label:
        return
    new_label = get_workspace_label(workspace_id)
    if new_label is not None and new_label != orig_label:
        success, err = rename_workspace(workspace_id, orig_label)
        if err == "unsupported":
            return
        if success:
            print(f"label: {workspace_id} {new_label} -> {orig_label}")
        else:
            detail = f" {err}" if err else ""
            print(f"label-failed: {workspace_id}{detail}")


def pinned_workspace_label(current: str, main_checkout: Path) -> str:
    """Name to pin: a worker tab's directory name becomes the main checkout name."""
    import audit  # lazy: keeps seat's import cost unchanged for other commands

    prefixes = audit.charter_prefixes(audit.workspace_repos(main_checkout))
    for prefix in prefixes:
        if re.match(rf"^{re.escape(prefix)}-[a-z][a-z0-9]*$", current):
            return main_checkout.name
    return current


def pin_workspace_label(workspace_id: str, main_checkout: Path) -> None:
    """Make the caller's workspace label explicit so closing its first tab cannot drift it.

    Reports on stderr so stdout keeps the `claimed: <pane>` contract unchanged.
    """
    if not workspace_id:
        return
    current = get_workspace_label(workspace_id)
    if not current:
        sys.stderr.write(f"label-failed: {workspace_id} cannot read label\n")
        return
    label = pinned_workspace_label(current, main_checkout)
    success, err = rename_workspace(workspace_id, label)
    if err == "unsupported":
        return
    if success:
        sys.stderr.write(f"label: pinned {workspace_id} {label}\n")
    else:
        detail = f" {err}" if err else ""
        sys.stderr.write(f"label-failed: {workspace_id}{detail}\n")


def agent_status_failure(agent_data: dict | None) -> str | None:
    if not agent_data:
        return "unknown"
    status = agent_data.get("agent_status")
    if not isinstance(status, str) or not status.strip():
        return "unknown"
    status = status.strip().lower()
    if status == "unknown":
        return "unknown"
    if status not in {"idle", "done"}:
        return "busy"
    return None


def cmd_retire(pane: str, marker: str) -> int:
    """Retire an old lead pane after takeover.

    Three checks must all pass before the pane is closed:
      (a) HANDED-OFF appears after the marker in the recent-unwrapped output.
      (b) No background tasks (checked via process-info + ps AND status line).
      (c) Input box is empty (checked via visible screen).

    Any herdr failure → ``kept: <pane> unknown``.
    Agent name not ``lead-*`` → ``kept: <pane> not-a-lead``.
    """
    # Gate: agent name must start with "lead-"
    agent_data = get_herdr_agent(pane)
    if agent_data:
        name = agent_data.get("name") or ""
        if not name.startswith("lead-"):
            print(f"kept: {pane} not-a-lead")
            return 1
        if agent_data.get("pane_id") != pane:
            print(f"kept: {pane} unknown")
            return 1
    else:
        # Can't even look up the agent → unknown
        print(f"kept: {pane} unknown")
        return 1

    # Read recent-unwrapped for criterion (a)
    try:
        recent_output = terminal.read(pane, source="recent-unwrapped", lines=200)
    except terminal.TerminalError:
        print(f"kept: {pane} unknown")
        return 1

    # Read visible for criteria (b-screen) and (c)
    visible_lines = read_visible_pane(pane)
    if visible_lines is None:
        print(f"kept: {pane} unknown")
        return 1

    recent_lines = recent_output.splitlines()

    failures: list[str] = []

    # --- (a) HANDED-OFF after marker -----------------------------------------
    marker_idx = -1
    for i, line in enumerate(recent_lines):
        if marker in line:
            marker_idx = i

    handed_off_found = False
    if marker_idx >= 0:
        for line in recent_lines[marker_idx + 1:]:
            stripped = display_line(line)
            if stripped == "HANDED-OFF":
                handed_off_found = True
                break
    if not handed_off_found:
        failures.append("handed-off")

    # --- (b) No background tasks ---------------------------------------------
    bg_failure = background_failure(pane, visible_lines)
    if bg_failure:
        failures.append(bg_failure)

    # --- (c) Empty input box -------------------------------------------------
    input_box_failure = input_failure(pane, visible_lines)
    if input_box_failure:
        failures.append(input_box_failure)

    # --- Decision ------------------------------------------------------------
    if not failures:
        caller_workspace = (terminal.current_place() or "").strip()
        pane_workspace = str(agent_data.get("workspace_id") or "").strip()
        if not pane_workspace and ":" in pane:
            pane_workspace = pane.split(":")[0].strip()
        workspace_id = caller_workspace or pane_workspace
        orig_label = get_workspace_label(workspace_id) if workspace_id else None

        if not close_pane(pane):
            print(f"kept: {pane} unknown")
            return 1
        print(f"closed: {pane}")
        restore_workspace_label_if_changed(workspace_id, orig_label)
        return 0
    else:
        print(f"kept: {pane} {' '.join(failures)}")
        return 1


LEFTOVER_LEAD_NAME = re.compile(r"^lead-[a-z0-9_-]*-old[0-9]*$")


def cmd_retire_leftovers() -> int:
    """Close settled old lead panes in the caller's workspace and repository."""
    workspace_id = (terminal.current_place() or "").strip()
    if not workspace_id:
        print("missing: HERDR_WORKSPACE_ID")
        return 1

    agents = list_herdr_agents()
    if agents is None:
        print("unknown")
        return 1

    caller_pane = (terminal.current_ref() or "").strip()
    main_checkout = get_main_checkout()
    repo_paths = get_repo_paths(main_checkout)
    had_failure = False

    for listed_agent in agents:
        pane = str(listed_agent.get("pane_id") or "").strip()
        listed_name = str(listed_agent.get("name") or "")
        listed_workspace = str(listed_agent.get("workspace_id") or "").strip()
        listed_cwd = listed_agent.get("cwd") or listed_agent.get("foreground_cwd") or ""
        if (
            not pane
            or pane == caller_pane
            or listed_workspace != workspace_id
            or not LEFTOVER_LEAD_NAME.fullmatch(listed_name)
            or not is_under_repo(listed_cwd, repo_paths)
        ):
            continue

        current_agent = get_herdr_agent(pane)
        if current_agent is None:
            print(f"kept: {pane} {listed_name} unknown")
            had_failure = True
            continue

        current_name = str(current_agent.get("name") or "")
        current_workspace = str(current_agent.get("workspace_id") or "").strip()
        current_cwd = (
            current_agent.get("cwd")
            or current_agent.get("foreground_cwd")
            or ""
        )
        if (
            current_workspace != workspace_id
            or not LEFTOVER_LEAD_NAME.fullmatch(current_name)
            or not is_under_repo(current_cwd, repo_paths)
        ):
            continue

        failures: list[str] = []
        status_failure = agent_status_failure(current_agent)
        if status_failure:
            failures.append(status_failure)

        visible_lines = read_visible_pane(pane)
        if visible_lines is None:
            if "unknown" not in failures:
                failures.append("unknown")
        else:
            bg_failure = background_failure(pane, visible_lines)
            if bg_failure:
                failures.append(bg_failure)
            input_box_failure = input_failure(pane, visible_lines)
            if input_box_failure:
                failures.append(input_box_failure)

        if failures:
            print(f"kept: {pane} {current_name} {' '.join(failures)}")
            had_failure = True
            continue
        orig_label = get_workspace_label(workspace_id) if workspace_id else None
        if not close_pane(pane):
            print(f"kept: {pane} {current_name} unknown")
            had_failure = True
            continue
        print(f"closed: {pane} {current_name}")
        restore_workspace_label_if_changed(workspace_id, orig_label)

    return 1 if had_failure else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Lead seat coordinator.")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("check", help="Check seat availability")
    sub.add_parser("claim", help="Claim the seat")
    sub.add_parser("mine", help="Verify seat ownership")
    sub.add_parser("successor", help="Start a successor lead and confirm takeover")
    handover_parser = sub.add_parser(
        "handover",
        help="Write handover-exit intent marker and exit cleanly for hc lead-loop rotation",
    )
    handover_parser.add_argument("--reason", default="handover", help="Handover reason")
    handover_parser.add_argument(
        "--mark-only",
        action="store_true",
        help="Only write handover-exit.json marker without waiting or sending /exit",
    )
    handover_parser.add_argument(
        "--clear",
        action="store_true",
        help="Remove existing handover-exit.json marker",
    )
    handover_parser.add_argument(
        "--allow-missing-handoff",
        action="store_true",
        help="Allow marking handover even if HANDOFF.md is absent",
    )
    handover_parser.add_argument("--timeout", type=float, default=None, help="Wait timeout seconds")
    handover_parser.add_argument(
        "--ttl",
        type=float,
        default=HANDOVER_DEFAULT_TTL_SECONDS,
        help="Handover marker TTL in seconds",
    )
    sub.add_parser(
        "retire-leftovers",
        help="Retire settled old lead panes in the current workspace",
    )
    retire_parser = sub.add_parser("retire", help="Retire an old lead pane")
    retire_parser.add_argument("pane", help="Pane ID to retire")
    retire_parser.add_argument("--marker", required=True, help="Random marker from the takeover prompt")
    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        return 1
    if args.command == "check":
        return cmd_check()
    elif args.command == "claim":
        return cmd_claim()
    elif args.command == "mine":
        return cmd_mine()
    elif args.command == "successor":
        return cmd_successor()
    elif args.command == "handover":
        return cmd_handover(
            reason=args.reason,
            mark_only=args.mark_only,
            clear=args.clear,
            allow_missing_handoff=args.allow_missing_handoff,
            timeout=args.timeout,
            ttl=args.ttl,
        )
    elif args.command == "retire-leftovers":
        return cmd_retire_leftovers()
    elif args.command == "retire":
        return cmd_retire(args.pane, args.marker)
    return 1


if __name__ == "__main__":
    sys.exit(main())
