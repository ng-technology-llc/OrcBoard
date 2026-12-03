#!/usr/bin/env python3
"""Cleanup Herdr tabs, worktrees, branches, and state files for completed issues.

Follows lead v2 cleanup contract and invariants.
"""
from __future__ import annotations

import argparse
from collections import Counter
import fcntl
import json
import os
import re
import shutil
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from reclaim import (  # noqa: E402
    KEEP_UNREADABLE_EVIDENCE,
    OWNER_KEEP_EVIDENCE,
    RUNNING_EVIDENCE,
    SHELL_NAMES,
    WORKER_SUFFIX,
    pane_round_memo,
    pane_roots_round,
    Decision,
    ProcessGroup,
    container_verdict,
    IDLE_MINUTES_DEFAULT,
    POSTGRES_CLIENTS_SQL,
    idle_container_verdict,
    idle_group_verdict,
    coord_dir_for,
    default_target,
    gone_worker_mount,
    group_connections,
    herdr_pane_roots,
    is_pane_shell,
    is_worker_process,
    process_connections,
    process_groups,
    process_records,
    process_verdict,
    background_child_count,
    branch_prs,
    branch_verdict,
    charter_prefixes,
    owner_keep_names,
    owner_keep_verdict,
    issue_from_names,
    issue_verdict,
    judge as reclaim_judge,
    lead_pane_ids,
    pane_verdict,
    parse_name,
    worktree_issue,
    worktree_issue_at,
    worktree_records,
    worktree_verdict,
    directory_verdict,
    workspace_repos,
    FINISHED_FILE_NAME,
    FINISHED_VERSION,
    lead_finished,
    set_dry_run_finished,
    set_self_issue,
    worktree_started_at,
)
import coordfile  # noqa: E402


# Names herdr reports for an interactive shell. The read-only audit uses this
# same set when it decides a pane's foreground is idle.


def run_cmd(cmd: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True)


def skip_non_worker_process(pid: int, command_line: str) -> None:
    print(f"skipped: {pid} {command_line[:60]} shared-or-unknown")


def resolved_path(path: Path) -> Path:
    """Resolve a path while preserving the link location for comparison."""
    return path.parent.resolve() / path.name


def inside_worktree_root(path: Path, worktree_root: Path) -> bool:
    """Whether path lies under worktree_root, comparing both as real paths (#994).

    macOS resolves /tmp to /private/tmp, and a root may be a symlink; comparing
    unresolved paths would drop a group this cleanup owns.
    """
    return path_at_or_under(path.resolve(), worktree_root.resolve())


def path_at_or_under(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def get_processes_cwds() -> list[tuple[int, str, Path]]:
    """Return a list of (pid, command_name, cwd_path) for processes whose cwd can be determined."""
    try:
        res = run_cmd(["lsof", "-d", "cwd", "-F", "pcn"])
    except Exception:
        return []
    records: list[tuple[int, str, Path]] = []
    cur_pid: int | None = None
    cur_cmd = ""
    for line in res.stdout.splitlines():
        if not line:
            continue
        code, val = line[0], line[1:]
        if code == "p":
            try:
                cur_pid = int(val)
            except ValueError:
                cur_pid = None
            cur_cmd = ""
        elif code == "c":
            cur_cmd = val
        elif code == "n" and cur_pid is not None:
            clean_val = val
            if clean_val.endswith(" (deleted)"):
                clean_val = clean_val[:-10].strip()
            try:
                p = Path(clean_val).resolve()
                records.append((cur_pid, cur_cmd, p))
            except Exception:
                pass
    return records


def process_cmdline(
    pid: int,
    table: dict[int, Any],
    fallback: str = "",
) -> str:
    """Return a pid's command line from a get_process_table() snapshot, else fallback."""
    entry = table.get(pid)
    if entry is not None:
        cmd = entry[-1]
        if isinstance(cmd, str) and cmd.strip():
            return " ".join(cmd.split())
    return fallback


def is_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    # On Unix, zombie processes (waiting for parent reap) still respond to signal 0.
    # Check if process is in zombie state ('Z').
    res = run_cmd(["ps", "-p", str(pid), "-o", "state="])
    if res.returncode != 0:
        return False
    state = res.stdout.strip()
    if not state or state.startswith("Z"):
        return False
    return True


def stop_process(pid: int, cmd_desc: str, dry_run: bool) -> bool:
    if dry_run:
        print(f"would-stop: {pid} {cmd_desc[:80]}")
        return True

    if not is_pid_alive(pid):
        print(f"stopped: {pid} {cmd_desc[:80]}")
        return True

    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        print(f"stopped: {pid} {cmd_desc[:80]}")
        return True
    except PermissionError:
        print(f"kept: {pid} permission-denied")
        return False
    except OSError as e:
        print(f"kept: {pid} {e}")
        return False

    deadline = time.time() + 3.0
    while time.time() < deadline:
        if not is_pid_alive(pid):
            print(f"stopped: {pid} {cmd_desc[:80]}")
            return True
        time.sleep(0.05)

    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        print(f"stopped: {pid} {cmd_desc[:80]}")
        return True
    except PermissionError:
        print(f"kept: {pid} permission-denied")
        return False
    except OSError as e:
        print(f"kept: {pid} {e}")
        return False

    kill_deadline = time.time() + 1.0
    while time.time() < kill_deadline:
        if not is_pid_alive(pid):
            print(f"stopped: {pid} {cmd_desc[:80]}")
            return True
        time.sleep(0.05)

    print(f"kept: {pid} kill-failed")
    return False


def get_process_table() -> dict[int, tuple[int, int, str]]:
    """Return pid -> (parent pid, pgid, command line) for every visible process (#882)."""
    res = run_cmd(["ps", "-axo", "pid=,ppid=,pgid=,command="])
    if res.returncode != 0:
        return {}
    table: dict[int, tuple[int, int, str]] = {}
    for line in res.stdout.splitlines():
        fields = line.strip().split(None, 3)
        if len(fields) < 2:
            continue
        try:
            pid = int(fields[0])
            ppid = int(fields[1])
            if len(fields) >= 3 and fields[2].isdigit():
                pgid = int(fields[2])
                cmd = fields[3] if len(fields) > 3 else ""
            else:
                pgid = pid
                cmd = line.strip().split(None, 2)[2] if len(line.strip().split(None, 2)) > 2 else ""
            table[pid] = (ppid, pgid, cmd)
        except (ValueError, IndexError):
            continue
    return table


def process_tree(root_pids: list[int], table: dict[int, Any]) -> list[int]:
    """Return roots and all descendants, children before their parent."""
    children: dict[int, list[int]] = {}
    for pid, entry in table.items():
        ppid = entry[0]
        children.setdefault(ppid, []).append(pid)

    deepest_first: list[int] = []
    seen: set[int] = set()

    def visit(pid: int) -> None:
        if pid in seen or pid not in table:
            return
        seen.add(pid)
        for child in children.get(pid, []):
            visit(child)
        deepest_first.append(pid)

    for root in root_pids:
        visit(root)
    return deepest_first


def stop_process_group(
    group: ProcessGroup,
    table: dict[int, Any],
    dry_run: bool,
    stopped_pids: set[int],
    *,
    repo: Path | None = None,
    worktree_root: Path | None = None,
    coord_dir: Path | None = None,
    prefixes: set[str] | None = None,
    target: str = "main",
    keep_set: set[str] | None = None,
    pane_roots: set[int] | None = None,
    registered: set[Path] | None = None,
    started_at: datetime | None = None,
) -> bool:
    """Stop all worker processes in a reclaimed process group in children-first order (#882)."""
    connections = group_connections([m["pid"] for m in group.members])
    cmd_line = process_cmdline(group.leader_pid, table, fallback=group.leader.get("command", ""))
    verdict = process_verdict(
        pid=group.leader_pid,
        command=cmd_line,
        cwd=group.worktree_dir,
        deleted=False,
        connections=connections,
        repo=repo,
        worktree_root=worktree_root,
        coord_dir=coord_dir,
        prefixes=prefixes or set(),
        target=target,
        keep_set=keep_set or set(),
        pane_roots=pane_roots,
        registered=registered,
        started_at=started_at,
        group_workspace=group.workspace,
        group_commands=[m.get("command", "") for m in group.members],
        ambiguous_group=group.ambiguous,
        group_pids=[m["pid"] for m in group.members],
    )
    if verdict.verdict != "reclaim":
        print(f"kept: {group.leader_pid} {verdict.evidence}")
        for m in group.members:
            stopped_pids.add(m["pid"])
        return False

    if dry_run:
        stop_process(group.leader_pid, cmd_line, dry_run=True)
        for m in group.members:
            stopped_pids.add(m["pid"])
        return True

    root_pid = group.leader_pid
    order = process_tree([root_pid], table)
    for m in group.members:
        if m["pid"] not in order:
            order.insert(0, m["pid"])

    stopped_all = True
    for pid in order:
        if pid in stopped_pids:
            continue
        if pid in {os.getpid(), os.getppid()}:
            continue
        p_cmd = process_cmdline(
            pid,
            table,
            fallback=next((m.get("command", "") for m in group.members if m["pid"] == pid), ""),
        )
        if not is_worker_process(p_cmd):
            continue
        ok = stop_process(pid, p_cmd, dry_run=False)
        stopped_pids.add(pid)
        if not ok:
            stopped_all = False

    return stopped_all


def get_tab_panes_for_processes(tab_id: str) -> list[dict]:
    all_panes = get_herdr_panes()
    panes = [
        p for p in all_panes
        if str(p.get("tab_id") or "").strip() == tab_id
    ]
    for tab in get_herdr_tabs():
        if str(tab.get("tab_id") or "").strip() != tab_id:
            continue
        known = {str(p.get("pane_id") or "").strip() for p in panes}
        for pane in get_tab_panes(tab, all_panes, []):
            pane_id = str(pane.get("pane_id") or "").strip()
            if pane_id and pane_id not in known:
                panes.append(pane)
                known.add(pane_id)
        break
    return panes


def snapshot_tab_processes(tab_id: str) -> list[tuple[int, str]]:
    """Capture each pane shell and every descendant before its tab closes."""
    roots: list[int] = []
    for pane in get_tab_panes_for_processes(tab_id):
        pane_id = str(pane.get("pane_id") or "").strip()
        if not pane_id:
            continue
        pinfo = get_pane_process_info(pane_id)
        if pinfo is None and isinstance(pane.get("process_info"), dict):
            pinfo = pane["process_info"]
        if not isinstance(pinfo, dict):
            continue
        shell_pid = pinfo.get("shell_pid")
        if isinstance(shell_pid, int) and shell_pid > 0:
            roots.append(shell_pid)
        for proc in pinfo.get("foreground_processes", []):
            if not isinstance(proc, dict):
                continue
            pid = proc.get("pid")
            if isinstance(pid, int) and pid > 0:
                roots.append(pid)

    table = get_process_table()
    return [
        (pid, table[pid][-1])
        for pid in process_tree(roots, table)
        if pid not in {os.getpid(), os.getppid()}
    ]


def stop_tab_processes(
    processes: list[tuple[int, str]],
    dry_run: bool,
    quiet: bool = False,
) -> set[int]:
    """Stop worker processes from a closed tab, leaving shared infrastructure alone."""
    targets: list[tuple[int, str]] = []
    for pid, cmd_line in processes:
        if not is_worker_process(cmd_line):
            if not quiet and not is_pane_shell(cmd_line):
                skip_non_worker_process(pid, cmd_line)
            continue
        targets.append((pid, cmd_line))

    if dry_run:
        for pid, cmd_line in targets:
            if not quiet:
                print(f"would-stop: {pid} {cmd_line[:80]}")
        return {pid for pid, _ in targets}

    live: list[tuple[int, str]] = []
    for pid, cmd_line in targets:
        if not is_pid_alive(pid):
            if not quiet:
                print(f"stopped: {pid} {cmd_line[:80]}")
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            live.append((pid, cmd_line))
        except ProcessLookupError:
            if not quiet:
                print(f"stopped: {pid} {cmd_line[:80]}")
        except OSError as exc:
            if not quiet:
                print(f"kept: {pid} {exc}")

    deadline = time.monotonic() + 5.0
    while live and time.monotonic() < deadline:
        live = [(pid, cmd) for pid, cmd in live if is_pid_alive(pid)]
        if live:
            time.sleep(0.05)

    survivors: list[tuple[int, str]] = []
    for pid, cmd_line in live:
        try:
            os.kill(pid, signal.SIGKILL)
            survivors.append((pid, cmd_line))
        except ProcessLookupError:
            if not quiet:
                print(f"stopped: {pid} {cmd_line[:80]}")
        except OSError as exc:
            if not quiet:
                print(f"kept: {pid} {exc}")

    kill_deadline = time.monotonic() + 1.0
    while survivors and time.monotonic() < kill_deadline:
        survivors = [(pid, cmd) for pid, cmd in survivors if is_pid_alive(pid)]
        if survivors:
            time.sleep(0.05)

    stopped = {pid for pid, _ in targets} - {pid for pid, _ in survivors}
    if not quiet:
        live_ids = {pid for pid, _ in survivors}
        for pid, cmd_line in targets:
            if pid in live_ids:
                print(f"kept: {pid} kill-failed")
            else:
                print(f"stopped: {pid} {cmd_line[:80]}")
    return stopped


def registered_for_stop(repo: Path | None) -> set[Path] | None:
    """The registered worktrees the process rule reads; None when git could not say (#825).

    A caller without a repository passes none, so every worktree-root workspace
    reads as an orphan. Every production caller passes its repository.
    """
    if repo is None:
        return set()
    return get_registered_worktrees(repo)


def pane_roots_for(command_line: str) -> set[int] | None:
    """Herdr's pane shells, read only for a shell command; no other process is a pane shell (#825)."""
    return herdr_pane_roots() if is_pane_shell(command_line) else set()


def stop_processes_in_worktree(
    worktree_path: Path,
    worktree_root: Path,
    dry_run: bool,
    stopped_pids: set[int],
    all_procs: list[tuple[int, str, Path]] | None = None,
    *,
    repo: Path | None = None,
    prefixes: set[str] | None = None,
    target: str = "main",
    keep_set: set[str] | None = None,
    coord_dir: Path | None = None,
    draft_roots: list[Path] | None = None,
) -> None:
    """Stop each worker process in this worktree that process_verdict reclaims (#825)."""
    if all_procs is None:
        all_procs = get_processes_cwds()
    if worktree_path.is_symlink():
        return
    registered = registered_for_stop(repo)
    if registered is None:
        return
    table = get_process_table()
    target_resolved = worktree_path.resolve()
    root_resolved = worktree_root.resolve()

    # Stop any detached process groups attributed to this worktree (#882)
    proc_records = process_records()
    if proc_records:
        cwd_map = {pid: path for pid, _, path in all_procs}
        groups = process_groups(
            proc_records,
            cwd_map,
            worktree_root=root_resolved,
            repo=repo,
            registered=registered,
            draft_roots=draft_roots,
        )
        for g in groups:
            # Only a group under this cleanup's own worktree root is ours to stop (#994).
            if (
                g.worktree_dir is not None
                and inside_worktree_root(g.worktree_dir, worktree_root)
                and (
                    g.worktree_dir.resolve() == target_resolved
                    or g.workspace == target_resolved.name
                )
            ):
                stop_process_group(
                    g,
                    table,
                    dry_run=dry_run,
                    stopped_pids=stopped_pids,
                    repo=repo,
                    worktree_root=root_resolved,
                    coord_dir=coord_dir or (coord_dir_for(repo) if repo is not None else None),
                    prefixes=prefixes,
                    target=target,
                    keep_set=keep_set,
                    registered=registered,
                )

    for pid, cmd_name, proc_cwd in all_procs:
        if pid in stopped_pids:
            continue
        if pid in {os.getpid(), os.getppid()}:
            continue
        try:
            if not path_at_or_under(target_resolved, root_resolved):
                continue
            if (
                proc_cwd == target_resolved
                or target_resolved in proc_cwd.parents
            ):
                cmd_line = process_cmdline(pid, table, fallback=cmd_name)
                if not is_worker_process(cmd_line) and is_worker_process(cmd_name):
                    cmd_line = cmd_name
                if not is_worker_process(cmd_line):
                    skip_non_worker_process(pid, cmd_line)
                    continue
                verdict = process_verdict(
                    pid=pid,
                    command=cmd_line,
                    cwd=proc_cwd,
                    deleted=not proc_cwd.exists(),
                    connections=process_connections(pid),
                    repo=repo,
                    worktree_root=root_resolved,
                    coord_dir=coord_dir or (coord_dir_for(repo) if repo is not None else None),
                    prefixes=prefixes or set(),
                    target=target,
                    keep_set=keep_set or set(),
                    pane_roots=pane_roots_for(cmd_line),
                    registered=registered,
                )
                if verdict.verdict != "reclaim":
                    print(f"kept: {pid} {verdict.evidence}")
                    continue
                stop_process(pid, cmd_line, dry_run=dry_run)
                stopped_pids.add(pid)
        except Exception:
            continue


def sweep_orphan_worktree_processes(
    repo: Path,
    worktree_root: Path,
    dry_run: bool,
    stopped_pids: set[int],
    keep_set: set[str] | None = None,
    all_procs: list[tuple[int, str, Path]] | None = None,
    *,
    prefixes: set[str] | None = None,
    target: str = "main",
    draft_roots: list[Path] | None = None,
) -> None:
    """Stop the orphaned worker processes that process_verdict reclaims (#825)."""
    if all_procs is None:
        all_procs = get_processes_cwds()
    wt_root_resolved = worktree_root.resolve()
    keep = keep_set or set()
    registered = get_registered_worktrees(repo)
    if registered is None:
        return
    table = get_process_table()

    # Stop any detached process groups attributed to orphan worktrees (#882)
    proc_records = process_records()
    if proc_records:
        cwd_map = {pid: path for pid, _, path in all_procs}
        groups = process_groups(
            proc_records,
            cwd_map,
            worktree_root=wt_root_resolved,
            repo=repo,
            registered=registered,
            draft_roots=draft_roots,
        )
        for g in groups:
            if g.worktree_dir is None:
                continue
            wt_dir = g.worktree_dir
            # Only a group under this cleanup's own worktree root is ours to stop (#994).
            if not inside_worktree_root(wt_dir, wt_root_resolved):
                continue
            if wt_dir.exists() and is_registered_worktree(wt_dir, registered):
                continue
            stop_process_group(
                g,
                table,
                dry_run=dry_run,
                stopped_pids=stopped_pids,
                repo=repo,
                worktree_root=wt_root_resolved,
                coord_dir=coord_dir_for(repo),
                prefixes=prefixes,
                target=target,
                keep_set=keep,
                registered=registered,
            )

    for pid, cmd_name, proc_cwd in all_procs:
        if pid in stopped_pids:
            continue
        if pid in {os.getpid(), os.getppid()}:
            continue
        if proc_cwd == wt_root_resolved:
            continue
        try:
            rel = proc_cwd.relative_to(wt_root_resolved)
        except ValueError:
            continue

        if not rel.parts:
            continue

        wt_dir = wt_root_resolved / rel.parts[0]
        if wt_dir.exists() and is_registered_worktree(wt_dir, registered):
            continue
        if str(pid) in keep or rel.parts[0] in keep:
            continue
        cmd_line = process_cmdline(pid, table, fallback=cmd_name)
        if not is_worker_process(cmd_line) and is_worker_process(cmd_name):
            cmd_line = cmd_name
        if not is_worker_process(cmd_line):
            skip_non_worker_process(pid, cmd_line)
            continue
        verdict = process_verdict(
            pid=pid,
            command=cmd_line,
            cwd=proc_cwd,
            deleted=not proc_cwd.exists(),
            connections=process_connections(pid),
            repo=repo,
            worktree_root=wt_root_resolved,
            coord_dir=coord_dir_for(repo),
            prefixes=prefixes or set(),
            target=target,
            keep_set=keep,
            pane_roots=pane_roots_for(cmd_line),
            registered=registered,
        )
        if verdict.verdict != "reclaim":
            print(f"kept: {pid} {verdict.evidence}")
            continue
        stop_process(pid, cmd_line, dry_run=dry_run)
        stopped_pids.add(pid)


# #2413: running ng.worktree containers and detached process groups of a worktree that
# stays registered but nobody uses. reclaim.py judges (idle_container_verdict,
# idle_group_verdict); this only acts on a "stop" answer.
IDLE_INSPECT_FORMAT = "{{.State.Running}}\t{{.State.StartedAt}}\t{{.HostConfig.AutoRemove}}\t{{json .Config.Env}}"
DOCKER_TIME_RE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)$")


def parse_docker_time(text: str) -> datetime | None:
    """docker's RFC 3339 time with up to nine fractional digits, or None (#2413)."""
    match = DOCKER_TIME_RE.match(text.strip())
    if match is None:
        return None
    base, fraction, zone = match.groups()
    stamp = base + (f".{(fraction or '')[:6].ljust(6, '0')}") + ("+00:00" if zone == "Z" else zone)
    try:
        return datetime.fromisoformat(stamp)
    except ValueError:
        return None


def read_process_cwds() -> dict[int, Path] | None:
    """pid -> working directory as lsof reads it; None when lsof could not say (#2413)."""
    try:
        res = run_cmd(["lsof", "-d", "cwd", "-F", "pcn"])
    except OSError:
        return None
    if res.returncode not in (0, 1):
        return None
    cwds: dict[int, Path] = {}
    cur_pid: int | None = None
    for line in res.stdout.splitlines():
        if line.startswith("p"):
            try:
                cur_pid = int(line[1:])
            except ValueError:
                cur_pid = None
        elif line.startswith("n") and cur_pid is not None:
            value = line[1:]
            if value.endswith(" (deleted)"):
                value = value[: -len(" (deleted)")].strip()
            if value.startswith("/"):
                cwds[cur_pid] = Path(value)
    return cwds or None


def idle_container_facts(name: str) -> tuple[bool, datetime | None, int | None, bool | None] | None:
    """(running, State.StartedAt, Postgres client connections, HostConfig.AutoRemove) of one container (#2413).

    None when docker inspect cannot say. StartedAt and AutoRemove are None when
    unreadable; the count is None when it cannot be read or the container is
    not Postgres.
    """
    try:
        inspected = run_cmd(["docker", "inspect", "-f", IDLE_INSPECT_FORMAT, name])
    except OSError:
        return None
    if inspected.returncode != 0:
        return None
    fields = inspected.stdout.strip().split("\t", 3)
    if len(fields) < 2 or fields[0].strip() not in ("true", "false"):
        return None
    running = fields[0].strip() == "true"
    started_at = parse_docker_time(fields[1])
    auto_text = fields[2].strip() if len(fields) > 2 else ""
    auto_remove = True if auto_text == "true" else False if auto_text == "false" else None
    if not running:
        return False, started_at, None, auto_remove
    user = "postgres"
    try:
        env = json.loads(fields[3]) if len(fields) > 3 else []
    except ValueError:
        env = []
    for item in env if isinstance(env, list) else []:
        key, _, value = str(item).partition("=")
        if key == "POSTGRES_USER" and value.strip():
            user = value.strip()
    try:
        counted = run_cmd(["docker", "exec", name, "psql", "-U", user, "-d", "postgres", "-Atc", POSTGRES_CLIENTS_SQL])
    except OSError:
        return running, started_at, None, auto_remove
    text = counted.stdout.strip()
    if counted.returncode != 0 or not text.isdigit():
        return running, started_at, None, auto_remove
    return running, started_at, int(text), auto_remove


def stop_idle_worktree_resources(
    repo: Path,
    worktree_root: Path,
    coord_dir: Path,
    keep_set: set[str],
    dry_run: bool,
    idle_minutes: float = IDLE_MINUTES_DEFAULT,
    stopped_pids: set[int] | None = None,
    draft_roots: list[Path] | None = None,
) -> None:
    """docker stop idle ng.worktree containers and stop orphan dev servers in registered worktrees (#2413).

    Every fact is read once for the whole pass. The volume stays; removing a
    container stays with reap_worktree_containers.
    """
    stopped = stopped_pids if stopped_pids is not None else set()
    root = worktree_root.resolve()
    registered = get_registered_worktrees(repo)
    processes = process_records()
    cwd_map = read_process_cwds()
    pane_roots = herdr_pane_roots()

    try:
        listed = run_cmd(
            [
                "docker", "ps", "--filter", "label=ng.worktree", "--filter", "status=running",
                "--format", '{{.Names}}\t{{.Label "ng.worktree"}}',
            ]
        )
    except OSError:
        listed = None
    if listed is not None and listed.returncode == 0:
        now = datetime.now(timezone.utc)
        for line in listed.stdout.splitlines():
            name, separator, raw_path = line.partition("\t")
            name, raw_path = name.strip(), raw_path.strip()
            if not separator or not name or not raw_path or not Path(raw_path).is_absolute():
                continue
            worktree = Path(raw_path)
            if not inside_worktree_root(worktree, root):
                continue
            facts = idle_container_facts(name)
            if facts is not None and not facts[0]:
                continue
            started_at, connections, auto_remove = (facts[1], facts[2], facts[3]) if facts is not None else (None, None, None)
            verdict = idle_container_verdict(
                names=name,
                worktree=worktree,
                worktree_root=root,
                coord_dir=coord_dir,
                keep_set=keep_set,
                registered=registered,
                processes=processes,
                cwd_map=cwd_map,
                pane_roots=pane_roots,
                started_at=started_at,
                connections=connections,
                now=now,
                idle_minutes=idle_minutes,
                auto_remove=auto_remove,
            )
            if verdict.verdict != "stop":
                if verdict.evidence in (OWNER_KEEP_EVIDENCE, KEEP_UNREADABLE_EVIDENCE, "keep"):
                    print(f"kept: container {name} {verdict.evidence}")
                continue
            if dry_run:
                print(f"would-stop: container {name} worktree={worktree}")
                continue
            result = run_cmd(["docker", "stop", name])
            if result.returncode == 0:
                print(f"stopped: container {name} worktree={worktree}")
            else:
                print(f"kept: container {name} stop-failed")

    if not processes:
        return
    groups = process_groups(
        processes,
        cwd_map or {},
        worktree_root=root,
        repo=repo,
        registered=registered or set(),
        pane_roots=pane_roots,
        draft_roots=draft_roots,
        include_single=True,
    )
    table = {p["pid"]: (p["ppid"], p["pgid"], p["command"]) for p in processes}
    for group in groups:
        if group.worktree_dir is None or not inside_worktree_root(group.worktree_dir, root):
            continue
        pids = [m["pid"] for m in group.members]
        verdict = idle_group_verdict(
            group=group,
            worktree_root=root,
            coord_dir=coord_dir,
            keep_set=keep_set,
            registered=registered,
            processes=processes,
            cwd_map=cwd_map,
            pane_roots=pane_roots,
            connections=group_connections(pids),
        )
        if verdict.verdict != "stop":
            continue
        cmd_line = process_cmdline(group.leader_pid, table, fallback=group.leader.get("command", ""))
        if dry_run:
            stop_process(group.leader_pid, cmd_line, dry_run=True)
            stopped.update(pids)
            continue
        order = process_tree([group.leader_pid], table)
        order = [pid for pid in pids if pid not in order] + order
        for pid in order:
            if pid in {os.getpid(), os.getppid()}:
                continue
            p_cmd = process_cmdline(pid, table)
            if not is_worker_process(p_cmd):
                continue
            stop_process(pid, p_cmd, dry_run=False)
            stopped.add(pid)


# Counting files another user owns stops here; more is reported as "1000+" (#2450).
NOT_OWNED_COUNT_LIMIT = 1000


def count_not_owned(path: Path) -> str:
    """How many entries under path (path included) another user owns: "" for none, else "<n>" or "1000+".

    The current user cannot delete them, so a directory holding any is left whole instead of being
    deleted half way into a broken directory (#2450). Links are not followed; an entry that cannot
    be read is not counted.
    """
    uid = os.geteuid()
    count = 0

    def seen(entry: Path) -> bool:
        nonlocal count
        try:
            if os.lstat(entry).st_uid != uid:
                count += 1
        except OSError:
            pass
        return count > NOT_OWNED_COUNT_LIMIT

    if seen(path):
        return f"{NOT_OWNED_COUNT_LIMIT}+"
    for top, dirs, files in os.walk(path):
        for name in (*dirs, *files):
            if seen(Path(top, name)):
                return f"{NOT_OWNED_COUNT_LIMIT}+"
    return str(count) if count else ""


def clean_unregistered_directories(
    repo: Path,
    worktree_root: Path,
    coord_dir: Path,
    prefix: str,
    keep_set: set[str],
    proc_dry_run: bool,
) -> None:
    """Judge and remove unregistered non-git directories under worktree_root (#883)."""
    registered_paths = registered_worktree_paths(repo)
    if registered_paths is None:
        return
    registered_now = {_resolved_or_self(p) for p in registered_paths}
    # #1580: the judgment phase shares one process listing across directories;
    # the re-check before a delete below still reads it fresh.
    judged_snapshot: tuple[list, dict] | None = None
    for child in sorted(worktree_root.iterdir()):
        if child.is_symlink() or not child.is_dir():
            continue
        if _resolved_or_self(child) in registered_now or child in registered_now:
            continue
        if judged_snapshot is None:
            judged_snapshot = (get_processes_cwds(), get_process_table())
        all_procs, table = judged_snapshot
        pids = processes_in_worktree(child, all_procs=all_procs, table=table)
        decision = directory_verdict(
            path=child,
            repo=repo,
            coord_dir=coord_dir,
            prefixes={prefix},
            pids=pids,
            keep_set=keep_set,
        )
        if decision.verdict == "reclaim":
            if proc_dry_run:
                print(f"would-remove: directory {child.name}")
            else:
                all_procs = get_processes_cwds()
                table = get_process_table()
                pids = processes_in_worktree(child, all_procs=all_procs, table=table)
                re_decision = directory_verdict(
                    path=child,
                    repo=repo,
                    coord_dir=coord_dir,
                    prefixes={prefix},
                    pids=pids,
                    keep_set=keep_set,
                )
                if re_decision.verdict == "reclaim":
                    not_owned = count_not_owned(child)
                    if not_owned:
                        print(f"kept: directory {child.name} not-owned={not_owned}")
                        continue
                    try:
                        shutil.rmtree(child)
                    except Exception:
                        pass
                    if child.exists():
                        print(f"kept: directory {child.name} delete-failed")
                    else:
                        print(f"removed: directory {child.name}")
                else:
                    print(f"kept: directory {child.name} {re_decision.evidence}")
        else:
            print(f"kept: directory {child.name} {decision.evidence}")


def is_issue_finished(issue: str, repo: Path, coord_dir: Path) -> bool:
    return issue_verdict(issue=issue, repo=repo, coord_dir=coord_dir)[0] is True


def find_issue_worktrees(
    prefix: str,
    issue: str,
    label: str,
    agent: dict | None,
    worktree_root: Path,
    coord_dir: Path,
) -> list[Path]:
    results: list[Path] = []
    worker_re = re.compile(rf"^{re.escape(prefix)}-([a-z])([0-9]+){WORKER_SUFFIX}$")
    relay_re = re.compile(rf"^{re.escape(prefix)}-q([0-9]+)$")

    if worktree_root.is_dir():
        for p in worktree_root.iterdir():
            if not p.is_dir() or p.is_symlink():
                continue
            if p.name == label or p.name == f"issue-{issue}":
                if p not in results:
                    results.append(p)
                continue
            m_r = relay_re.match(p.name)
            if m_r and m_r.group(1) == issue:
                if p not in results:
                    results.append(p)
                continue
            m_w = worker_re.match(p.name)
            if m_w and m_w.group(2) == issue:
                if p not in results:
                    results.append(p)
                continue

    relay_file = coord_dir / f"relay-{issue}.json"
    if relay_file.is_file():
        try:
            rdata = json.loads(relay_file.read_text(encoding="utf-8"))
            workers_field = rdata.get("workers")
            if isinstance(workers_field, dict):
                for val in workers_field.values():
                    wt_name = None
                    if isinstance(val, dict):
                        wt_name = val.get("worktree") or val.get("name")
                    elif isinstance(val, str):
                        wt_name = val
                    if wt_name:
                        wt_path = Path(wt_name)
                        if not wt_path.is_absolute():
                            wt_path = worktree_root / wt_name
                        if (
                            wt_path.is_dir()
                            and not wt_path.is_symlink()
                            and path_at_or_under(resolved_path(wt_path), worktree_root.resolve())
                            and wt_path not in results
                        ):
                            results.append(wt_path)
        except Exception:
            pass

    if agent:
        cwd = agent.get("cwd") or agent.get("foreground_cwd")
        if cwd:
            try:
                p_cwd = Path(cwd).resolve()
                rel = p_cwd.relative_to(worktree_root.resolve())
                if rel.parts:
                    cand = worktree_root.resolve() / rel.parts[0]
                    if cand.is_dir() and cand not in results:
                        results.append(cand)
            except Exception:
                pass

    return results


def find_role_worktrees(prefix: str, worktree_root: Path) -> dict[str, list[Path]]:
    results: dict[str, list[Path]] = {}
    if not worktree_root.is_dir():
        return results
    for path in worktree_root.iterdir():
        if not path.is_dir() or path.is_symlink():
            continue
        parsed = parse_name(path.name, {prefix})
        if parsed is not None and parsed.kind in {"worker", "relay"}:
            results.setdefault(parsed.number, []).append(path)
    return results


def is_numberless_role_worktree_name(prefix: str, name: str) -> bool:
    return re.fullmatch(rf"{re.escape(prefix)}-[a-z][a-z_-]*", name) is not None


def get_coord_dir(repo: Path, custom_coord: Path | None = None) -> Path:
    if custom_coord is not None:
        return custom_coord
    claude_coord = repo / ".claude" / "coord"
    if claude_coord.is_dir():
        return claude_coord
    return repo / ".scratch" / "coord"


def get_repo_paths(main_checkout: Path, worktree_root: Path) -> list[Path]:
    paths = [main_checkout.resolve(), worktree_root.resolve()]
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


def get_registered_worktrees(repo: Path) -> set[Path] | None:
    res = run_cmd(["git", "-C", str(repo), "worktree", "list", "--porcelain"])
    if res.returncode != 0:
        return None
    registered: set[Path] = set()
    for line in res.stdout.splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree "):].strip())
            registered.add(path.parent.resolve() / path.name)
    return registered


def get_prunable_worktrees(repo: Path) -> set[Path] | None:
    res = run_cmd(["git", "-C", str(repo), "worktree", "list", "--porcelain"])
    if res.returncode != 0:
        return None
    prunable: set[Path] = set()
    current: Path | None = None
    for line in res.stdout.splitlines():
        if line.startswith("worktree "):
            path = Path(line[len("worktree "):].strip())
            current = path.parent.resolve() / path.name
        elif line.startswith("prunable ") and current is not None:
            prunable.add(current)
    return prunable


def is_registered_worktree(path: Path, registered: set[Path]) -> bool:
    if path.is_symlink():
        return False
    return path.parent.resolve() / path.name in registered


def processes_in_worktree(
    path: Path,
    all_procs: list[tuple[int, str, Path]] | None = None,
    table: dict[int, tuple[int, str]] | None = None,
) -> list[int]:
    """The pids whose cwd or arguments name this worktree, sorted."""
    if all_procs is None:
        all_procs = get_processes_cwds()
    if table is None:
        table = get_process_table()
    target = resolved_path(path)
    target_text = str(target)
    matches: set[int] = set()
    for pid, cmd_name, proc_cwd in all_procs:
        if pid in {os.getpid(), os.getppid()}:
            continue
        try:
            resolved_cwd = resolved_path(proc_cwd)
        except Exception:
            resolved_cwd = proc_cwd
        if resolved_cwd == target or target in resolved_cwd.parents:
            matches.add(pid)
            continue

        cmd_line = process_cmdline(pid, table, fallback=cmd_name)
        try:
            parts = shlex.split(cmd_line)
        except ValueError:
            parts = cmd_line.split()
        for part in parts:
            if part == target_text:
                matches.add(pid)
                break
            try:
                candidate = Path(part)
                if candidate.is_absolute() and path_at_or_under(
                    resolved_path(candidate), target
                ):
                    matches.add(pid)
                    break
            except (OSError, ValueError):
                continue
    return sorted(matches)


def count_processes_in_worktree(
    path: Path,
    all_procs: list[tuple[int, str, Path]] | None = None,
    table: dict[int, tuple[int, str]] | None = None,
) -> int:
    return len(processes_in_worktree(path, all_procs=all_procs, table=table))


class WorktreeJudge:
    """One run's worktree judgments (#823): the shared verdict plus a process snapshot.

    The snapshot is read again with refresh() after anything stops processes,
    so a verdict never relies on a process table older than the stop.
    """

    def __init__(self, prefix: str, repo: Path, coord_dir: Path, target: str) -> None:
        self.prefixes = {prefix}
        self.repo = repo
        self.coord_dir = coord_dir
        self.target = target
        self.refresh()

    def refresh(self) -> None:
        self._procs = get_processes_cwds()
        self._table = get_process_table() if self._procs else {}

    def pids(self, path: Path) -> list[int] | None:
        # No process listing means a running worker cannot be ruled out.
        if not self._procs:
            return None
        return processes_in_worktree(path, all_procs=self._procs, table=self._table)

    def worktree_verdict(self, path: Path) -> Decision:
        return worktree_verdict(
            path=path,
            repo=self.repo,
            coord_dir=self.coord_dir,
            prefixes=self.prefixes,
            target=self.target,
            pids=self.pids(path),
        )

    def worktree_verdict_without_processes(self, path: Path) -> Decision:
        """The verdict as if no process ran there: what protects a worktree before anything stops (#856)."""
        return worktree_verdict(
            path=path,
            repo=self.repo,
            coord_dir=self.coord_dir,
            prefixes=self.prefixes,
            target=self.target,
            pids=[],
        )


def registered_worktree_paths(repo: Path) -> list[Path] | None:
    """Every worktree git registers for repo except the main checkout; None when git cannot say."""
    records = worktree_records(repo)
    if records is None:
        return None
    return [record["path"] for record in records[1:]]


def is_still_registered(repo: Path, path: Path) -> bool:
    records = worktree_records(repo) or []
    wanted = _resolved_or_self(path)
    return any(_resolved_or_self(record["path"]) == wanted for record in records[1:])


def remove_reclaimed_worktree(
    judge: WorktreeJudge,
    path: Path,
    repo: Path,
    worktree_root: Path | None,
    dry_run: bool,
    stopped_pids: set[int],
) -> bool:
    """Delete one registered worktree, and only when the shared verdict says reclaim (#823).

    Returns True when the worktree is gone, or would be in a dry run.
    """
    decision = judge.worktree_verdict(path)
    if decision.verdict != "reclaim":
        print(f"kept: worktree {path.name} {decision.evidence}")
        return False
    if decision.evidence in ("prunable", "missing-directory"):
        if dry_run:
            print(f"would-remove: worktree {path.name} {decision.evidence}")
            return True
        pruned = run_cmd(["git", "-C", str(repo), "worktree", "prune"])
        if pruned.returncode != 0:
            print(f"kept: worktree {path.name} prune-failed")
            return False
        if is_still_registered(repo, path):
            # git keeps a locked registration; say so instead of reporting it removed.
            print(f"kept: worktree {path.name} locked")
            return False
        print(f"removed: worktree {path.name} {decision.evidence}")
        return True
    if dry_run:
        print(f"would-remove: worktree {path.name}")
        return True
    not_owned = count_not_owned(path)
    if not_owned:
        # Left whole: a delete that stops half way leaves a broken directory behind (#2450).
        print(f"kept: worktree {path.name} not-owned={not_owned}")
        return False
    stop_processes_in_worktree(
        worktree_path=path,
        worktree_root=worktree_root or path.parent,
        dry_run=False,
        stopped_pids=stopped_pids,
        repo=repo,
        prefixes=judge.prefixes,
        target=judge.target,
    )
    removed = run_cmd(["git", "-C", str(repo), "worktree", "remove", "--force", str(path)])
    if removed.returncode != 0:
        print(f"kept: worktree {path.name} delete-failed")
        return False
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    if path.exists():
        print(f"kept: worktree {path.name} delete-failed")
        return False
    print(f"removed: worktree {path.name}")
    return True


class KeepSet(set):
    """The --keep names joined with the project's keep.json targets (#859).

    ``owner`` holds the keep.json ones, so output can say owner-keep rather than keep.
    """

    def __init__(self, items=(), owner=()) -> None:
        super().__init__(set(items) | set(owner))
        self.owner = frozenset(owner)


def keep_label(keep_set: set[str], names) -> str:
    """'owner-keep' when a keep.json target is among names, else 'keep' (#859)."""
    owner = getattr(keep_set, "owner", frozenset())
    return "owner-keep" if any(name in owner for name in names) else "keep"


def keep_names(path: Path, issue: str | None, prefix: str) -> set[str]:
    """Every name that --keep or keep.json could name this worktree by: its name, its path, its issue."""
    names = {path.name, str(path)}
    if issue is not None:
        names |= {f"#{issue}", issue, f"issue-{issue}", f"{prefix}-q{issue}"}
    return names


def kept_by_keep_set(path: Path, issue: str | None, keep_set: set[str], prefix: str) -> bool:
    """Whether --keep names this worktree, its path, or its issue (#N, N, issue-N, <prefix>-qN)."""
    if not keep_set:
        return False
    return bool(keep_names(path, issue, prefix) & keep_set)


def reap_registered_worktrees(
    judge: WorktreeJudge,
    repo: Path,
    dry_run: bool,
    stopped_pids: set[int] | None = None,
    skip_issues: set[str] | None = None,
    keep_set: set[str] | None = None,
    prefix: str = "",
) -> None:
    """Judge the registered worktrees no issue flow handled, and delete the ones that reclaim.

    ``skip_issues`` are issues the caller already decided this run; their
    worktrees are the caller's decision, not this scan's (#823 review).
    """
    paths = registered_worktree_paths(repo)
    if paths is None:
        return
    for path in paths:
        decision = judge.worktree_verdict(path)
        if decision.issue is not None and decision.issue in (skip_issues or set()):
            continue
        if kept_by_keep_set(path, decision.issue, keep_set or set(), prefix):
            label = keep_label(keep_set or set(), keep_names(path, decision.issue, prefix))
            print(f"kept: worktree {path.name} {label}")
            continue
        remove_reclaimed_worktree(judge, path, repo, None, dry_run, stopped_pids or set())


def _resolved_or_self(path: Path) -> Path:
    try:
        return resolved_path(path)
    except OSError:
        return path


def _registered_paths_of_issue(judge: WorktreeJudge, repo: Path, issue: str) -> list[Path]:
    """Registered worktrees whose issue is ``issue``, by branch first and then name."""
    records = worktree_records(repo) or []
    found: list[Path] = []
    for record in records[1:]:
        if worktree_issue(record["path"].name, record.get("branch"), judge.prefixes) == issue:
            found.append(record["path"])
    return found


def merged_heads_of(issue: str, repo: Path) -> list[str]:
    """Head commits of the merged PRs of issue-<n>. Empty when GitHub cannot say."""
    coord = coord_dir_for(repo)
    verdict = reclaim_judge(issue=issue, repo=repo, coord_dir=coord)
    heads = list(verdict.heads)
    prs = branch_prs(issue, repo)
    if prs:
        for pr in prs:
            if pr.get("state") == "MERGED" or bool(pr.get("mergedAt")):
                h = str(pr.get("headRefOid") or "").strip()
                if re.fullmatch(r"[0-9a-fA-F]{40,64}", h) and h not in heads:
                    heads.append(h)
    return heads


def reap_worktree_containers(
    prefix: str,
    repo: Path,
    coord_dir: Path,
    dry_run: bool,
    worktree_root: Path | None = None,
) -> None:
    """Remove a labelled container only when container_verdict reclaims it (#825).

    docker rm -v deletes the anonymous volume with the database, so the verdict
    is the worktree's own; a container the Owner keeps is reported as kept.
    """
    try:
        listed = run_cmd(
            [
                "docker",
                "ps",
                "-a",
                "--filter",
                "label=ng.worktree",
                "--format",
                '{{.Names}}\t{{.Label "ng.worktree"}}',
            ]
        )
    except OSError:
        print("skipped: docker unavailable")
        return
    if listed.returncode != 0:
        print("skipped: docker unavailable")
        return

    registered = get_registered_worktrees(repo)
    if registered is None:
        return
    target = default_target(repo)
    for line in listed.stdout.splitlines():
        name, separator, raw_path = line.partition("\t")
        if not separator or not name or not raw_path:
            continue
        worktree_path = Path(raw_path)
        if not worktree_path.is_absolute():
            continue
        # Neither under this project's worktree root nor registered here: another project's
        # container, which the audit reports and cleanup leaves alone.
        if not is_registered_worktree(worktree_path, registered) and not (
            worktree_root is not None and path_at_or_under(worktree_path, worktree_root.resolve())
        ):
            continue
        verdict = container_verdict(
            names=name,
            worktree=worktree_path,
            repo=repo,
            coord_dir=coord_dir,
            prefixes={prefix},
            target=target,
        )
        if verdict.verdict != "reclaim":
            if verdict.evidence in (OWNER_KEEP_EVIDENCE, KEEP_UNREADABLE_EVIDENCE):
                print(f"kept: container {name} {verdict.evidence}")
            continue

        if dry_run:
            print(f"would-remove: container {name}")
            continue
        removed = run_cmd(["docker", "rm", "-f", "-v", name])
        if removed.returncode == 0:
            print(f"removed: container {name}")
        else:
            print(f"kept: container {name} remove-failed")

    reap_unlabelled_worker_containers(
        repo=repo,
        coord_dir=coord_dir,
        dry_run=dry_run,
        worktree_root=worktree_root,
    )


# docker inspect: the running flag, then one line per mount: type, source, volume name.
UNLABELLED_INSPECT_FORMAT = "{{.State.Running}}\n{{range .Mounts}}{{.Type}}\t{{.Source}}\t{{.Name}}\n{{end}}"


def read_container_state(name: str) -> tuple[bool, list[str], list[str]] | None:
    """Whether a container runs, its mount sources and its volume names; None when docker cannot say (#1758)."""
    try:
        inspected = run_cmd(["docker", "inspect", "-f", UNLABELLED_INSPECT_FORMAT, name])
    except OSError:
        return None
    if inspected.returncode != 0:
        return None
    lines = inspected.stdout.splitlines()
    if not lines or lines[0].strip() not in ("true", "false"):
        return None
    sources: list[str] = []
    volumes: list[str] = []
    for line in lines[1:]:
        fields = line.split("\t")
        if len(fields) != 3:
            continue
        kind, source, volume = (field.strip() for field in fields)
        if source:
            sources.append(source)
        if kind == "volume" and volume:
            volumes.append(volume)
    return lines[0].strip() == "true", sources, volumes


def reap_unlabelled_worker_containers(
    repo: Path,
    coord_dir: Path,
    dry_run: bool,
    worktree_root: Path | None = None,
) -> None:
    """Remove an unlabelled container whose worker mount is gone, keeping its volumes (#1758).

    Only this project's Worktree root counts; audit lists other projects' containers.
    The container must not run, keep.json must not name it, and its mount must still
    be gone just before removal. The removal is docker rm -f without -v, so every
    volume stays.
    """
    try:
        listed = run_cmd(["docker", "ps", "-a", "--format", '{{.Names}}\t{{.Label "ng.worktree"}}'])
    except OSError:
        return
    if listed.returncode != 0:
        return

    root = worktree_root or (repo.parent / f"{repo.name}-wt")
    for line in listed.stdout.splitlines():
        name, _, label = line.partition("\t")
        name = name.strip()
        if not name or label.strip():
            continue
        state = read_container_state(name)
        if state is None:
            continue
        running, sources, volumes = state
        verdict = container_verdict(
            names=name,
            worktree=None,
            repo=repo,
            coord_dir=coord_dir,
            prefixes=set(),
            target=default_target(repo),
            mounts=sources,
            worker_root=root,
            running=running,
        )
        if verdict.verdict != "reclaim":
            if verdict.evidence in (OWNER_KEEP_EVIDENCE, KEEP_UNREADABLE_EVIDENCE, RUNNING_EVIDENCE):
                print(f"kept: container {name} {verdict.evidence}")
            continue
        source = gone_worker_mount(sources, root)
        if source is None:
            continue
        volumes_text = ",".join(volumes) or "-"
        if dry_run:
            print(f"would-remove: container {name} mount={source} volumes-kept={volumes_text}")
            continue
        if os.path.exists(source):
            print(f"kept: container {name} mount-present")
            continue
        removed = run_cmd(["docker", "rm", "-f", name])
        if removed.returncode == 0:
            print(f"removed: container {name} mount={source} volumes-kept={volumes_text}")
        else:
            print(f"kept: container {name} remove-failed")


def has_unmerged_commits(repo: Path, ref: str, target: str, merged_heads: list[str]) -> bool:
    """Return whether ref contains commits outside target and every merged PR head."""
    cmd = ["git", "-C", str(repo), "rev-list", "--count", ref, "--not", f"origin/{target}"]
    cmd.extend(merged_heads)
    res = run_cmd(cmd)
    if res.returncode != 0:
        return True
    try:
        return int(res.stdout.strip()) > 0
    except ValueError:
        return True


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


def get_herdr_tabs() -> list[dict]:
    res = run_cmd(["herdr", "tab", "list"])
    if res.returncode != 0:
        return []
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        if "result" in data and isinstance(data["result"], dict):
            return data["result"].get("tabs", [])
        return data.get("tabs", [])
    elif isinstance(data, list):
        return data
    return []


def get_herdr_agents() -> list[dict]:
    res = run_cmd(["herdr", "agent", "list"])
    if res.returncode != 0:
        return []
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        if "result" in data and isinstance(data["result"], dict):
            return data["result"].get("agents", [])
        return data.get("agents", [])
    elif isinstance(data, list):
        return data
    return []


def close_herdr_tab(tab_id: str, dry_run: bool, quiet: bool = False) -> bool:
    if dry_run:
        return True
    pane_processes = snapshot_tab_processes(tab_id)
    res = run_cmd(["herdr", "tab", "close", tab_id])
    if res.returncode == 0:
        stop_tab_processes(pane_processes, dry_run=False, quiet=quiet)
    return res.returncode == 0


def get_herdr_panes(workspace_id: str | None = None) -> list[dict]:
    cmd = ["herdr", "pane", "list"]
    if workspace_id:
        cmd.extend(["--workspace", workspace_id])
    res = run_cmd(cmd)
    if res.returncode != 0 and workspace_id:
        res = run_cmd(["herdr", "pane", "list"])
    if res.returncode != 0:
        return []
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        if "result" in data and isinstance(data["result"], dict):
            return data["result"].get("panes", [])
        return data.get("panes", [])
    elif isinstance(data, list):
        return data
    return []


def get_pane_process_info(pane_id: str) -> dict | None:
    """One pane's process info; shared across the run's round (#1580)."""
    return pane_round_memo(("info", pane_id), lambda: _read_pane_process_info(pane_id))


def _read_pane_process_info(pane_id: str) -> dict | None:
    res = run_cmd(["herdr", "pane", "process-info", "--pane", pane_id])
    if res.returncode != 0:
        return None
    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        return None
    if isinstance(data, dict):
        if "result" in data and isinstance(data["result"], dict):
            return data["result"].get("process_info", data["result"])
        return data.get("process_info", data)
    return None


def get_tab_workspace(tab: dict) -> str:
    ws = tab.get("workspace_id")
    if ws:
        return str(ws).strip()
    tab_id = str(tab.get("tab_id") or "").strip()
    if ":" in tab_id:
        return tab_id.split(":")[0]
    return ""


def get_tab_panes(tab: dict, all_panes: list[dict], all_agents: list[dict]) -> list[dict]:
    tab_id = str(tab.get("tab_id") or "").strip()
    panes: list[dict] = []
    seen: set[str] = set()

    for p in all_panes:
        if str(p.get("tab_id") or "").strip() == tab_id:
            pid = str(p.get("pane_id") or "").strip()
            if pid and pid not in seen:
                panes.append(p)
                seen.add(pid)

    for p in tab.get("panes", []):
        if isinstance(p, dict):
            pid = str(p.get("pane_id") or "").strip()
            if pid and pid not in seen:
                panes.append(p)
                seen.add(pid)
        elif isinstance(p, str) and p.strip():
            pid = p.strip()
            if pid not in seen:
                panes.append({"pane_id": pid, "tab_id": tab_id})
                seen.add(pid)

    for ag in all_agents:
        if str(ag.get("tab_id") or "").strip() == tab_id:
            pid = str(ag.get("pane_id") or "").strip()
            if pid and pid not in seen:
                panes.append({"pane_id": pid, "tab_id": tab_id, "agent": ag})
                seen.add(pid)

    for k in ("pane_id", "root_pane"):
        val = tab.get(k)
        if isinstance(val, str) and val.strip():
            pid = val.strip()
            if pid not in seen:
                panes.append({"pane_id": pid, "tab_id": tab_id})
                seen.add(pid)

    if not panes and tab_id:
        # If herdr list returned no panes for the tab (e.g. legacy test fixture or
        # single-pane tab), treat the tab itself as the pane so evaluate_tab_close
        # can inspect agent/issue state instead of aborting with unknown.
        panes.append({"pane_id": tab_id, "tab_id": tab_id})

    return panes


def find_agent_for_pane(
    p: dict,
    all_agents: list[dict],
    tab: dict,
    num_panes: int,
    prefix: str,
) -> dict | None:
    if isinstance(p.get("agent"), dict):
        return p["agent"]
    pid = str(p.get("pane_id") or "").strip()
    for ag in all_agents:
        if str(ag.get("pane_id") or "").strip() == pid:
            return ag
    tab_id = str(tab.get("tab_id") or "").strip()
    if num_panes == 1:
        for ag in all_agents:
            if str(ag.get("tab_id") or "").strip() == tab_id:
                return ag
        status = str(tab.get("agent_status") or "").strip().lower()
        name = str(tab.get("name") or tab.get("label") or "").strip()
        if status and name and (
            status != "unknown" or not name.startswith(f"{prefix}-")
        ):
            return {
                "name": name,
                "agent_status": tab.get("agent_status"),
                "pane_id": pid,
                "tab_id": tab_id,
            }
    return None


@dataclass(frozen=True)
class CloseContext:
    """What one cleanup run knows about its workspace (#824).

    ``registered`` is every prefix a lead charter names (charter_prefixes),
    ``lead_panes`` the lead panes in the seat files plus $HERDR_PANE_ID, and
    ``processes`` the process table rows (pid, ppid), or None when unreadable.
    ``prefix`` is the one prefix this run acts on.
    """

    prefix: str
    repo: Path
    coord_dir: Path
    registered: frozenset[str]
    lead_panes: frozenset[str]
    processes: list[dict] | None


def build_close_context(prefix: str, repo: Path, coord_dir: Path) -> CloseContext:
    repos = workspace_repos(repo)
    table = get_process_table()
    rows = [{"pid": pid, "ppid": entry[0]} for pid, entry in table.items()] if table else None
    return CloseContext(
        prefix=prefix,
        repo=repo,
        coord_dir=coord_dir,
        registered=frozenset(charter_prefixes(repos)) | {prefix},
        lead_panes=frozenset(lead_pane_ids(repos)),
        processes=rows,
    )


def evaluate_pane_close(
    pane: dict,
    agent: dict | None,
    tab_label: str,
    pane_count: int,
    ctx: CloseContext,
) -> tuple[bool, str]:
    """Whether this pane may be closed. The shared pane_verdict decides (#824); cleanup only acts on reclaim."""
    pane_id = str(pane.get("pane_id") or "").strip()
    pinfo: dict | None = None
    background: int | None = None
    if agent is None:
        pinfo = get_pane_process_info(pane_id)
        if pinfo is None and isinstance(pane.get("process_info"), dict):
            pinfo = pane["process_info"]
        if pinfo is not None and ctx.processes is not None:
            shell_pid = pinfo.get("shell_pid")
            background = background_child_count(
                shell_pid if isinstance(shell_pid, int) and not isinstance(shell_pid, bool) else None,
                pinfo,
                ctx.processes,
            )
    verdict = pane_verdict(
        pane_id=pane_id,
        tab_label=tab_label,
        agent=agent,
        prefix=ctx.prefix,
        registered=ctx.registered,
        lead_panes=ctx.lead_panes,
        pane_count=pane_count,
        pinfo=pinfo,
        background=background,
        repo=ctx.repo,
        coord_dir=ctx.coord_dir,
        cwd=pane.get("foreground_cwd") or pane.get("cwd"),
    )
    if verdict.verdict == "reclaim":
        return True, verdict.status if agent is not None and verdict.status else verdict.evidence
    return False, verdict.evidence


def evaluate_tab_close(
    tab: dict,
    all_panes: list[dict],
    all_agents: list[dict],
    ctx: CloseContext,
    keep_set: set[str],
) -> tuple[bool, str]:
    """A tab closes only when every pane in it is reclaim (#824)."""
    tab_id = str(tab.get("tab_id") or "").strip()
    label = str(tab.get("label") or tab.get("name") or "").strip()

    if tab_id in keep_set or label in keep_set:
        return False, keep_label(keep_set, (tab_id, label))

    panes = get_tab_panes(tab, all_panes, all_agents)
    if not panes:
        return False, "unknown"

    closable_reasons: list[str] = []
    for pane in panes:
        agent = find_agent_for_pane(pane, all_agents, tab, len(panes), ctx.prefix)
        closable, reason = evaluate_pane_close(pane, agent, label, len(panes), ctx)
        if not closable:
            return False, reason
        closable_reasons.append(reason)

    if "done" in closable_reasons:
        return True, "done"
    if "idle" in closable_reasons:
        return True, "idle"
    return True, "empty-shell"


def run_close_finished(
    prefix: str,
    repo: Path,
    workspace_id: str,
    coord_dir: Path,
    keep_set: set[str],
    yes: bool,
    dry_run: bool = False,
    worktree_root: Path | None = None,
    target: str = "main",
    idle_minutes: float = IDLE_MINUTES_DEFAULT,
) -> int:
    all_tabs = get_herdr_tabs()
    all_agents = get_herdr_agents()
    all_panes = get_herdr_panes(workspace_id)
    ctx = build_close_context(prefix, repo, coord_dir)

    ws_tabs = [
        t for t in all_tabs
        if get_tab_workspace(t) == workspace_id
    ]

    stopped_pids: set[int] = set()
    proc_dry_run = (not yes) or dry_run

    for tab in ws_tabs:
        tab_id = str(tab.get("tab_id") or "").strip()
        label = str(tab.get("label") or tab.get("name") or "").strip()
        display_label = label or tab_id

        closable, reason = evaluate_tab_close(
            tab=tab,
            all_panes=all_panes,
            all_agents=all_agents,
            ctx=ctx,
            keep_set=keep_set,
        )

        if closable:
            if yes:
                closed_ok = close_herdr_tab(tab_id, dry_run=dry_run)
                if closed_ok:
                    print(f"{'would-close' if dry_run else 'closed'}: {tab_id} {display_label}")
                else:
                    print(f"kept: {tab_id} {display_label} close-failed")
            else:
                print(f"would-close: {tab_id} {display_label} {reason}")

            if worktree_root and worktree_root.is_dir():
                panes = get_tab_panes(tab, all_panes, all_agents)
                for pane in panes:
                    agent = find_agent_for_pane(pane, all_agents, tab, len(panes), prefix)
                    agent_name = str(agent.get("name") or agent.get("label") or "").strip() if agent else ""
                    issue = issue_from_names(prefix, (agent_name, label))
                    if issue and is_issue_finished(issue=issue, repo=repo, coord_dir=coord_dir):
                        issue_wts = find_issue_worktrees(
                            prefix=prefix,
                            issue=issue,
                            label=label,
                            agent=agent,
                            worktree_root=worktree_root,
                            coord_dir=coord_dir,
                        )
                        for wt_path in issue_wts:
                            stop_processes_in_worktree(
                                worktree_path=wt_path,
                                worktree_root=worktree_root,
                                dry_run=proc_dry_run,
                                stopped_pids=stopped_pids,
                                repo=repo,
                                prefixes={prefix},
                                target=target,
                                keep_set=keep_set,
                            )
        else:
            print(f"kept: {tab_id} {display_label} {reason}")

    remote_known = True
    if not dry_run:
        fetch_res = run_cmd(["git", "-C", str(repo), "fetch", "--prune", "origin"])
        remote_known = fetch_res.returncode == 0
    judge = WorktreeJudge(prefix=prefix, repo=repo, coord_dir=coord_dir, target=target)
    cleanup_finished_resources(
        prefix=prefix,
        repo=repo,
        coord_dir=coord_dir,
        worktree_root=worktree_root,
        keep_set=keep_set,
        dry_run=dry_run,
        remote_known=remote_known,
        target=target,
        stopped_pids=stopped_pids,
        judge=judge,
        leftover_dry_run=proc_dry_run,
    )
    if worktree_root and worktree_root.is_dir():
        sweep_orphan_worktree_processes(
            repo=repo,
            worktree_root=worktree_root,
            dry_run=proc_dry_run,
            stopped_pids=stopped_pids,
            keep_set=keep_set,
            prefixes={prefix},
            target=target,
        )

    wt_root = worktree_root or (repo.parent / f"{repo.name}-wt")
    if wt_root and wt_root.is_dir():
        clean_unregistered_directories(
            repo=repo,
            worktree_root=wt_root,
            coord_dir=coord_dir,
            prefix=prefix,
            keep_set=keep_set,
            proc_dry_run=proc_dry_run,
        )

    reap_worktree_containers(
        prefix=prefix,
        repo=repo,
        coord_dir=coord_dir,
        dry_run=proc_dry_run,
        worktree_root=worktree_root,
    )
    if worktree_root and worktree_root.is_dir():
        stop_idle_worktree_resources(
            repo=repo,
            worktree_root=worktree_root,
            coord_dir=coord_dir,
            keep_set=keep_set,
            dry_run=proc_dry_run,
            idle_minutes=idle_minutes,
            stopped_pids=stopped_pids,
        )
    prune_finished_entries(
        coord_dir=coord_dir,
        repo=repo,
        worktree_root=worktree_root,
        dry_run=proc_dry_run,
    )
    return 0


# #1584: finished worktrees this run left unsure. One summary line and unsure-summary.json report them,
# so a growing pile is put to the Owner instead of sitting in the worktree root unnoticed.
UNSURE_SUMMARY_FILE_NAME = "unsure-summary.json"


@dataclass
class UnsureRun:
    judged: bool = False
    dry_run: bool = False
    project: str = ""
    coord_dir: Path | None = None
    entries: dict[str, str] = field(default_factory=dict)  # worktree name -> evidence


_unsure_run = UnsureRun()


def record_unsure_finished(
    repo: Path,
    coord_dir: Path,
    dry_run: bool,
    finished: list[Path],
    decisions: dict[Path, Decision],
    keep_set: set[str],
    prefix: str,
) -> None:
    """Remember each finished worktree whose verdict is unsure and that --keep or keep.json does not name (#1584)."""
    _unsure_run.judged = True
    _unsure_run.dry_run = dry_run
    _unsure_run.project = repo.name
    _unsure_run.coord_dir = coord_dir
    for path in finished:
        decision = decisions[path]
        if decision.verdict != "unsure":
            continue
        if kept_by_keep_set(path, decision.issue, keep_set, prefix):
            continue
        _unsure_run.entries[path.name] = decision.evidence


def unsure_summary_line(project: str, entries: dict[str, str]) -> str:
    reasons = Counter(entries.values())
    reason_text = "、".join(f"{reason} {count}" for reason, count in sorted(reasons.items())) or "无"
    return f"unsure-summary: {project} 已关单 {len(entries)} 个（原因：{reason_text}）"


def report_unsure_summary() -> None:
    """Print the run's summary line last, and write unsure-summary.json for watch.py (#1584).

    Nothing is printed when this run never judged finished worktrees, so a run that stopped early
    does not replace the last real count with zero. A dry run prints the line and writes nothing.
    """
    run = _unsure_run
    if not run.judged:
        return
    line = unsure_summary_line(run.project, run.entries)
    if run.dry_run or run.coord_dir is None:
        print(line, flush=True)
        return
    payload = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "project": run.project,
        "count": len(run.entries),
        "by_reason": dict(Counter(run.entries.values())),
        "dirs": sorted(run.entries),
        "line": line,
    }
    target = run.coord_dir / UNSURE_SUMMARY_FILE_NAME
    tmp = target.with_name(target.name + ".tmp")
    try:
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, target)
    except OSError as exc:
        sys.stderr.write(f"unsure-summary: cannot write {target}: {exc}\n")
    print(line, flush=True)


def cleanup_finished_resources(
    prefix: str,
    repo: Path,
    coord_dir: Path,
    worktree_root: Path | None,
    keep_set: set[str],
    dry_run: bool,
    remote_known: bool,
    target: str,
    stopped_pids: set[int],
    judge: WorktreeJudge,
    leftover_dry_run: bool = False,
) -> None:
    """Finished issues: stop their leftover processes, judge every registered worktree, then remove and clean branches (#823).

    Worktrees come from git's registration, not from the worktree root, so a
    worktree the Owner keeps elsewhere is judged by the same rule.
    """
    records = worktree_records(repo)
    if records is None:
        return
    paths = [record["path"] for record in records[1:]]
    branch_of = {record["path"]: record.get("branch") for record in records[1:]}
    # Finished issues first: their leftover worker processes stop before any judgment,
    # unless a protection holds the issue; the protections never read the process table (#856).
    finished_paths: dict[str, list[Path]] = {}
    numberless_finished_paths: list[Path] = []
    for path in paths:
        issue = worktree_issue(path.name, branch_of[path], judge.prefixes)
        if issue is not None:
            if is_issue_finished(issue, repo, coord_dir):
                finished_paths.setdefault(issue, []).append(path)
        else:
            if lead_finished(coord_dir, path.name, worktree_started_at(path)):
                numberless_finished_paths.append(path)
    pidless: dict[Path, Decision] = {}
    stopped_any = False
    for issue_paths in finished_paths.values():
        for path in issue_paths:
            pidless[path] = judge.worktree_verdict_without_processes(path)
            # process_verdict holds each process back under the #856 protections (#825).
            before = set(stopped_pids)
            stop_processes_in_worktree(
                worktree_path=path,
                worktree_root=worktree_root or path.parent,
                dry_run=dry_run,
                stopped_pids=stopped_pids,
                repo=repo,
                prefixes=judge.prefixes,
                target=judge.target,
                keep_set=keep_set,
                coord_dir=coord_dir,
            )
            stopped_any = stopped_any or stopped_pids != before
    for path in numberless_finished_paths:
        pidless[path] = judge.worktree_verdict_without_processes(path)
        before = set(stopped_pids)
        stop_processes_in_worktree(
            worktree_path=path,
            worktree_root=worktree_root or path.parent,
            dry_run=dry_run,
            stopped_pids=stopped_pids,
            repo=repo,
            prefixes=judge.prefixes,
            target=judge.target,
            keep_set=keep_set,
            coord_dir=coord_dir,
        )
        stopped_any = stopped_any or stopped_pids != before
    if stopped_any:
        judge.refresh()

    decisions = {path: judge.worktree_verdict(path) for path in paths}
    record_unsure_finished(
        repo=repo,
        coord_dir=coord_dir,
        dry_run=dry_run,
        finished=[*(path for issue_paths in finished_paths.values() for path in issue_paths), *numberless_finished_paths],
        decisions=decisions,
        keep_set=keep_set,
        prefix=prefix,
    )
    issue_of = {path: decisions[path].issue for path in paths}
    issue_names: set[str] = {issue for issue in issue_of.values() if issue}
    for relay_file in sorted(coord_dir.glob("relay-*.json")):
        match = re.fullmatch(r"relay-([0-9]+)\.json", relay_file.name)
        if match:
            issue_names.add(match.group(1))
    for args in (("branch", "--list", "issue-*"), ("branch", "-r", "--list", "origin/issue-*")):
        branch_res = run_cmd(["git", "-C", str(repo), *args])
        if branch_res.returncode != 0:
            continue
        for line in branch_res.stdout.splitlines():
            match = re.fullmatch(r"(?:\* )?(?:origin/)?issue-([0-9]+)", line.strip())
            if match:
                issue_names.add(match.group(1))

    handled: set[Path] = set()
    for issue in sorted(issue_names, key=int):
        owned = [path for path in paths if issue_of[path] == issue]
        relay_file = coord_dir / f"relay-{issue}.json"
        local_ref = f"refs/heads/issue-{issue}"
        remote_ref = f"refs/remotes/origin/issue-{issue}"
        has_local_branch = run_cmd(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", local_ref]).returncode == 0
        has_remote_branch = run_cmd(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", remote_ref]).returncode == 0
        if not owned and not relay_file.is_file() and not has_local_branch and not has_remote_branch:
            continue
        if not is_issue_finished(issue, repo, coord_dir):
            continue
        issue_keep_names = {f"{prefix}-q{issue}", f"issue-{issue}", f"#{issue}", issue} | {path.name for path in owned}
        if keep_set.intersection(issue_keep_names):
            print(f"kept: #{issue} {keep_label(keep_set, issue_keep_names)}")
            handled.update(owned)
            continue
        open_prs = branch_prs(issue, repo)
        if open_prs is not None and any(pr.get("state") == "OPEN" for pr in open_prs):
            # Checked before any removal: a review still open keeps the worktree too (#823 review).
            print(f"kept: #{issue} open-pr")
            handled.update(owned)
            continue
        if any(pidless[path].evidence == "uncommitted" for path in owned):
            # Judged without processes: the snapshot may show a process, not the work (#856).
            print(f"kept: #{issue} uncommitted")
        if any(decisions[path].verdict != "reclaim" for path in owned):
            # The kept worktree lines are printed below; its branches stay (rule 11).
            report_kept_branches(
                issue=issue,
                repo=repo,
                target=target,
                has_local_branch=has_local_branch,
                has_remote_branch=has_remote_branch,
            )
            continue
        removed_all = [
            remove_reclaimed_worktree(judge, path, repo, worktree_root, dry_run, stopped_pids)
            for path in owned
        ]
        handled.update(owned)
        if not all(removed_all):
            continue
        cleanup_issue_resources(
            prefix=prefix,
            issue=issue,
            repo=repo,
            coord_dir=coord_dir,
            worktree_root=worktree_root,
            keep_set=keep_set,
            dry_run=dry_run,
            remote_known=remote_known,
            stopped_pids=stopped_pids,
            judge=judge,
        )

    for path in paths:
        if path in handled:
            continue
        if path.name in keep_set or str(path) in keep_set:
            continue
        if issue_of[path] is None and is_numberless_role_worktree_name(prefix, path.name):
            if decisions[path].verdict != "reclaim":
                print(f"kept: worktree {path.name} {decisions[path].evidence}")
                continue
            if decisions[path].evidence != "lead-finished":
                print(f"kept: worktree {path.name} no-issue")
                continue
        remove_reclaimed_worktree(judge, path, repo, worktree_root, leftover_dry_run, stopped_pids)

    if worktree_root is not None and worktree_root.is_dir():
        registered_now = {_resolved_or_self(path) for path in paths}
        for child in sorted(worktree_root.iterdir()):
            if not child.is_dir() or child.is_symlink():
                continue
            if _resolved_or_self(child) in registered_now:
                continue
            if re.fullmatch(r"issue-[0-9]+", child.name) or parse_name(child.name, {prefix}) is not None:
                print(f"kept: worktree {child.name} not-a-worktree")


def report_kept_branches(
    issue: str,
    repo: Path,
    target: str,
    has_local_branch: bool,
    has_remote_branch: bool,
) -> None:
    """Say why a kept issue's branches stay. Nothing is deleted here."""
    heads = merged_heads_of(issue, repo)
    if has_local_branch:
        local = branch_verdict(f"issue-{issue}", repo, target, heads, remote=False)
        if local.verdict != "reclaim":
            print(f"kept: #{issue} {local.evidence}")
    if has_remote_branch:
        remote = branch_verdict(f"origin/issue-{issue}", repo, target, heads, remote=True)
        if remote.verdict != "reclaim":
            print(f"kept: #{issue} {remote.evidence}")


def cleanup_issue_resources(
    prefix: str,
    issue: str,
    repo: Path,
    coord_dir: Path,
    worktree_root: Path | None,
    keep_set: set[str],
    dry_run: bool,
    remote_known: bool,
    stopped_pids: set[int],
    judge: WorktreeJudge,
) -> bool:
    """Delete a finished issue's branches and relay file. Its worktrees are already gone (#823).

    execute_cleanup decides each branch with branch_verdict, so a branch with
    commits that neither a merged PR nor origin holds stays, and the rest goes.
    """
    relay_file = coord_dir / f"relay-{issue}.json"
    local_ref = f"refs/heads/issue-{issue}"
    remote_ref = f"refs/remotes/origin/issue-{issue}"
    has_local_branch = run_cmd(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", local_ref]).returncode == 0
    has_remote_branch = run_cmd(["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", remote_ref]).returncode == 0
    if not relay_file.is_file() and not has_local_branch and not has_remote_branch:
        return False
    if not remote_known and has_remote_branch:
        print(f"kept: #{issue} remote-unknown")
        has_remote_branch = False

    prs = branch_prs(issue, repo)
    if prs is not None and any(pr.get("state") == "OPEN" for pr in prs):
        print(f"kept: #{issue} open-pr")
        return False

    execute_cleanup(
        issue=issue,
        tabs=[],
        worktrees=[],
        worktree_root=worktree_root or repo,
        has_local_branch=has_local_branch,
        has_remote_branch=has_remote_branch,
        remote_known=remote_known,
        registered_worktrees=set(),
        relay_file=relay_file,
        workers=set(),
        keep_set=keep_set,
        is_self=False,
        dry_run=dry_run,
        repo=repo,
        relay_re=re.compile(rf"^{re.escape(prefix)}-q([0-9]+)$"),
        stopped_pids=stopped_pids,
        judge=judge,
    )
    return True


def load_finished_entries(coord_dir: Path) -> list[dict] | None:
    path = coord_dir / FINISHED_FILE_NAME
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("version") != FINISHED_VERSION:
        return None
    entries = data.get("entries")
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if not isinstance(entry, dict) or "name" not in entry or "finished_at" not in entry:
            return None
    return entries


def record_finished_names(coord_dir: Path, names: list[str]) -> bool:
    entries = load_finished_entries(coord_dir)
    if entries is None:
        return False
    now_iso = datetime.now(timezone.utc).isoformat()
    existing = {str(e.get("name", "")).strip(): i for i, e in enumerate(entries)}
    for raw_name in names:
        name = raw_name.strip()
        if not name:
            continue
        if name in existing:
            entries[existing[name]]["finished_at"] = now_iso
        else:
            entries.append({"name": name, "finished_at": now_iso})
            existing[name] = len(entries) - 1
    coordfile.replace_file(
        coord_dir / FINISHED_FILE_NAME,
        {"version": FINISHED_VERSION, "entries": entries},
        "finished-",
    )
    return True


def prune_finished_entries(
    coord_dir: Path,
    repo: Path,
    worktree_root: Path | None,
    dry_run: bool,
) -> None:
    if dry_run:
        return
    path = coord_dir / FINISHED_FILE_NAME
    if not path.is_file():
        return
    entries = load_finished_entries(coord_dir)
    if not entries:
        return

    # Check 1: herdr tabs & agents
    tab_res = run_cmd(["herdr", "tab", "list"])
    if tab_res.returncode != 0:
        return
    try:
        tab_data = json.loads(tab_res.stdout)
    except Exception:
        return
    tabs_list = (tab_data.get("result", {}).get("tabs") if isinstance(tab_data, dict) else None)
    if tabs_list is None and isinstance(tab_data, dict):
        tabs_list = tab_data.get("tabs", [])
    if not isinstance(tabs_list, list):
        return

    agent_res = run_cmd(["herdr", "agent", "list"])
    if agent_res.returncode != 0:
        return
    try:
        agent_data = json.loads(agent_res.stdout)
    except Exception:
        return
    agents_list = (agent_data.get("result", {}).get("agents") if isinstance(agent_data, dict) else None)
    if agents_list is None and isinstance(agent_data, dict):
        agents_list = agent_data.get("agents", [])
    if not isinstance(agents_list, list):
        return

    # Check 2: worktrees
    records = worktree_records(repo)
    if records is None:
        return
    registered_names = {record["path"].name for record in records[1:]}

    # Check 3: process table
    ps_res = run_cmd(["ps", "-axo", "pid=,ppid=,command="])
    if ps_res.returncode != 0:
        return
    procs = get_processes_cwds()
    if procs is None:
        return

    active_tab_names = {
        str(t.get("label") or t.get("name") or "").strip()
        for t in tabs_list
    }
    active_agent_names = {
        str(a.get("name") or a.get("label") or "").strip()
        for a in agents_list
    }

    remaining_entries = []
    for entry in entries:
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        if name in active_tab_names or name in active_agent_names:
            remaining_entries.append(entry)
            continue
        if name in registered_names:
            remaining_entries.append(entry)
            continue
        if worktree_root is not None and (worktree_root / name).exists():
            remaining_entries.append(entry)
            continue
        if worktree_root is not None:
            wt_path = (worktree_root / name).resolve()
            proc_alive = any(
                proc_cwd == wt_path or wt_path in proc_cwd.parents
                for _, _, proc_cwd in procs
            )
            if proc_alive:
                remaining_entries.append(entry)
                continue
        # Tab, worktree, and process are all confirmed absent! Prune this entry.

    if len(remaining_entries) != len(entries):
        coordfile.replace_file(
            path,
            {"version": FINISHED_VERSION, "entries": remaining_entries},
            "finished-",
        )


# One cleanup run at a time (#2450): the run that acts holds <coord>/cleanup.lock until it exits.
CLEANUP_LOCK_FILE_NAME = "cleanup.lock"
_cleanup_lock_fd: int | None = None


def take_cleanup_lock(coord_dir: Path, entry: str) -> tuple[bool, str]:
    """Take the coord directory's cleanup lock without waiting, as relay.py takes its post-merge lock.

    Returns (True, "") when this run holds it; its holder line ``pid <pid> <entry>`` is written into the
    file, and the lock goes when the process exits. Returns (False, holder) when another run holds it,
    and raises OSError when the lock file cannot be created or opened.
    """
    global _cleanup_lock_fd
    coord_dir.mkdir(parents=True, exist_ok=True)
    lock_path = coord_dir / CLEANUP_LOCK_FILE_NAME
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        holder = os.pread(fd, 256, 0).decode("utf-8", "replace").strip() or "unknown"
        os.close(fd)
        return False, holder
    except OSError:
        os.close(fd)
        raise
    os.ftruncate(fd, 0)
    os.write(fd, f"pid {os.getpid()} {entry}\n".encode("utf-8"))
    _cleanup_lock_fd = fd
    return True, ""


def _main() -> int:
    parser = argparse.ArgumentParser(description="Lead facts-based cleanup coordinator.")
    parser.add_argument("--prefix", required=True, help="Repository prefix (e.g. ab)")
    parser.add_argument("--repo", type=Path, required=True, help="Main repo checkout directory")
    parser.add_argument("--worktree-root", type=Path, default=None, help="Worktree root directory")
    parser.add_argument("--close-finished", action="store_true", help="Close finished tabs in the current Herdr workspace")
    parser.add_argument(
        "--yes",
        action="store_true",
        help=(
            "Only close tabs; worktree, branch, relay-file, and orphan-process "
            "cleanup still run without it. For a complete preview, use --dry-run."
        ),
    )
    parser.add_argument("--keep", action="append", default=[], help="Keep tab or agent names")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Complete preview: print every action, including tab closing, without modifying",
    )
    parser.add_argument("--self", dest="self_issue", help="Self issue number when relay cleans up itself")
    parser.add_argument("--target", default="main", help="Target branch (default main)")
    parser.add_argument("--coord-dir", type=Path, default=None, help="Coordination directory")
    parser.add_argument(
        "--finish",
        action="append",
        default=[],
        help="Declare one-off worker name finished in finished.json",
    )
    parser.add_argument(
        "--idle-minutes",
        type=float,
        default=IDLE_MINUTES_DEFAULT,
        help=(
            "Every run also stops what a dead worker left in a worktree that stays registered (#2413): "
            "a running container labelled ng.worktree under the worktree root is stopped with docker stop "
            "(its volume is kept; removal stays with the finished-worktree rule; a docker run --rm container is "
            "kept, since stopping it would delete it and its volumes) when the worktree has no "
            "live agent or test process, the container started at least this many minutes ago "
            f"(default {IDLE_MINUTES_DEFAULT}) and its Postgres has no client connection; a detached process "
            "group such as an orphan vite dev server in such a worktree, even a lone process, with no connection, "
            "is stopped too. "
            "Anything unreadable (Herdr, ps, lsof, docker, git worktree list) keeps both; keep.json and --keep "
            "keep both. Previews print would-stop:."
        ),
    )
    parser.add_argument(
        "--draft-root",
        type=Path,
        default=None,
        help="Optional Claude session draft root directory",
    )

    args = parser.parse_args()
    if args.draft_root:
        os.environ["LEAD_DRAFT_ROOT"] = str(args.draft_root)

    if not args.close_finished and args.worktree_root is None:
        parser.error("the following arguments are required: --worktree-root")

    prefix = args.prefix
    if args.finish:
        if not args.close_finished:
            print("failed: --finish requires --close-finished")
            return 2
        for raw_name in args.finish:
            name = raw_name.strip()
            if not name.startswith(f"{prefix}-"):
                print(f"failed: {name} prefix does not match --prefix {prefix}")
                return 2
            # The same parse the close pass uses: a name it reads no issue
            # from is not refused here for "having" one (#2628).
            parsed = parse_name(name, {prefix})
            if parsed is not None and parsed.number:
                print(f"failed: {name} has an issue number; its issue decides")
                return 2
            if not re.fullmatch(rf"{re.escape(prefix)}-[a-z][^0-9\s]\S*", name):
                print(f"failed: invalid finish name {name}")
                return 2

    repo = args.repo.resolve()
    coord_dir = get_coord_dir(repo, args.coord_dir)

    if args.finish:
        now_dt = datetime.now(timezone.utc)
        if args.dry_run:
            set_dry_run_finished(coord_dir, {name.strip(): now_dt for name in args.finish if name.strip()})
        else:
            if not record_finished_names(coord_dir, [name.strip() for name in args.finish if name.strip()]):
                print(f"failed: {coord_dir / FINISHED_FILE_NAME} cannot be written")
                return 1

    # A run that acts takes the lock after --finish is recorded and before it reads or touches anything
    # else; a preview only reads, so it neither takes nor waits for the lock (#2450).
    if not args.dry_run:
        if args.close_finished:
            entry = "close-finished"
        else:
            entry = "worktree-root"
            if args.self_issue:
                entry += f" --self {str(args.self_issue).strip()}"
        lock_path = coord_dir / CLEANUP_LOCK_FILE_NAME
        try:
            held, holder = take_cleanup_lock(coord_dir, entry)
        except OSError as exc:
            print(f"failed: cleanup lock {lock_path}: {exc.strerror or exc}")
            return 1
        if not held:
            print(f"skipped: cleanup running ({holder})")
            return 0

    keep_set: set[str] = set()
    for item in args.keep:
        for part in item.split(","):
            part = part.strip()
            if part:
                keep_set.add(part)
    # The Owner's keep.json for this project joins the --keep set (#859); an unreadable file stops here.
    owner_names = owner_keep_names(coord_dir)
    if owner_names is None:
        print(f"missing: {coord_dir / 'keep.json'} cannot be read; nothing was closed or removed")
        return 1
    keep_set = KeepSet(keep_set, owner_names)

    if args.close_finished:
        workspace_id = os.environ.get("HERDR_WORKSPACE_ID", "").strip()
        if not workspace_id:
            print("missing: HERDR_WORKSPACE_ID")
            return 1
        resolved_wt_root = (
            args.worktree_root.resolve()
            if args.worktree_root
            else (repo.parent / f"{repo.name}-wt").resolve()
        )
        return run_close_finished(
            prefix=prefix,
            repo=repo,
            workspace_id=workspace_id,
            coord_dir=coord_dir,
            keep_set=keep_set,
            yes=args.yes,
            dry_run=args.dry_run,
            worktree_root=resolved_wt_root,
            target=args.target,
            idle_minutes=args.idle_minutes,
        )

    worktree_root = args.worktree_root.resolve()
    dry_run = args.dry_run
    self_issue = str(args.self_issue).strip() if args.self_issue else None
    target = args.target

    if self_issue is not None:
        set_self_issue(self_issue)
    else:
        set_self_issue(None)

    judge = WorktreeJudge(prefix=prefix, repo=repo, coord_dir=coord_dir, target=target)
    all_panes = get_herdr_panes()
    ctx = build_close_context(prefix, repo, coord_dir)

    repo_paths = get_repo_paths(repo, worktree_root)
    registered_worktrees = get_registered_worktrees(repo)

    # Naming patterns:
    # Worker: ^<prefix>-[a-z][0-9]+<WORKER_SUFFIX>$
    # Relay:  ^<prefix>-q[0-9]+$
    worker_re = re.compile(rf"^{re.escape(prefix)}-([a-z])([0-9]+){WORKER_SUFFIX}$")
    relay_re = re.compile(rf"^{re.escape(prefix)}-q([0-9]+)$")

    all_tabs = get_herdr_tabs()
    all_agents = get_herdr_agents()
    # Discover candidate issues from tabs, agents, worktrees, git branches, and coord files
    candidate_issues: set[str] = set()

    for tab in all_tabs:
        label = tab.get("label", "").strip()
        m_r = relay_re.match(label)
        if m_r:
            candidate_issues.add(m_r.group(1))
            continue
        m_w = worker_re.match(label)
        if m_w:
            candidate_issues.add(m_w.group(2))

    for ag in all_agents:
        name = ag.get("name", "").strip()
        cwd = ag.get("cwd") or ag.get("foreground_cwd") or ""
        if cwd and not is_under_repo(cwd, repo_paths):
            continue
        m_r = relay_re.match(name)
        if m_r:
            candidate_issues.add(m_r.group(1))
            continue
        m_w = worker_re.match(name)
        if m_w:
            candidate_issues.add(m_w.group(2))

    # Worktrees under worktree_root
    if worktree_root.is_dir():
        for p in worktree_root.iterdir():
            if not p.is_dir():
                continue
            m_r = relay_re.match(p.name)
            if m_r:
                candidate_issues.add(m_r.group(1))
                continue
            m_w = worker_re.match(p.name)
            if m_w:
                candidate_issues.add(m_w.group(2))
                continue
            m_iss = re.match(r"^issue-([0-9]+)$", p.name)
            if m_iss:
                candidate_issues.add(m_iss.group(1))

    # Git worktree list
    try:
        wt_list_res = run_cmd(["git", "-C", str(repo), "worktree", "list", "--porcelain"])
        if wt_list_res.returncode == 0:
            current_wt_path: Path | None = None
            for line in wt_list_res.stdout.splitlines():
                if line.startswith("worktree "):
                    current_wt_path = Path(line[len("worktree "):].strip()).resolve()
                elif line.startswith("branch "):
                    branch_ref = line[len("branch "):].strip()
                    m_br = re.search(r"issue-([0-9]+)$", branch_ref)
                    if m_br and current_wt_path:
                        try:
                            current_wt_path.relative_to(worktree_root)
                            candidate_issues.add(m_br.group(1))
                        except ValueError:
                            pass
    except Exception:
        pass

    # Git local branches
    b_res = run_cmd(["git", "-C", str(repo), "branch", "--list", "issue-*"])
    if b_res.returncode == 0:
        for line in b_res.stdout.splitlines():
            clean_b = line.replace("*", "").strip()
            m = re.match(r"^issue-([0-9]+)$", clean_b)
            if m:
                candidate_issues.add(m.group(1))

    # Git remote branches
    rb_res = run_cmd(["git", "-C", str(repo), "branch", "-r", "--list", "origin/issue-*"])
    if rb_res.returncode == 0:
        for line in rb_res.stdout.splitlines():
            clean_rb = line.strip()
            m = re.match(r"^origin/issue-([0-9]+)$", clean_rb)
            if m:
                candidate_issues.add(m.group(1))

    # Coord dir relay files
    if coord_dir.is_dir():
        for f in coord_dir.glob("relay-*.json"):
            m = re.match(r"^relay-([0-9]+)\.json$", f.name)
            if m:
                candidate_issues.add(m.group(1))

    # Filter out candidate issues that are not in this repo
    # An issue is in this repo if it has a branch, worktree under worktree_root, relay file, or an agent in this repo
    sorted_issues = sorted(candidate_issues, key=int)

    # --self N: only look at issue N, skip everything else
    if self_issue is not None:
        sorted_issues = [i for i in sorted_issues if i == self_issue]

    # Fetch and prune stale tracking refs before any cleanup decisions.
    fetch_ok = True
    if not dry_run:
        fetch_res = run_cmd(["git", "-C", str(repo), "fetch", "--prune", "origin"])
        if fetch_res.returncode != 0:
            fetch_ok = False

    stopped_pids: set[int] = set()

    for issue in sorted_issues:
        # Check associated tabs and agents
        issue_tabs: list[dict] = []
        issue_agents: list[dict] = []
        worker_names: set[str] = set()

        # Agents for this issue
        for ag in all_agents:
            name = ag.get("name", "").strip()
            cwd = ag.get("cwd") or ag.get("foreground_cwd") or ""
            if cwd and not is_under_repo(cwd, repo_paths):
                continue
            m_r = relay_re.match(name)
            m_w = worker_re.match(name)
            if (m_r and m_r.group(1) == issue) or (m_w and m_w.group(2) == issue):
                issue_agents.append(ag)
                if m_w and m_w.group(1) != "q":
                    worker_names.add(name)

        # Tabs for this issue
        agent_tab_ids = {ag.get("tab_id") for ag in issue_agents if ag.get("tab_id")}
        for tab in all_tabs:
            label = tab.get("label", "").strip()
            tab_id = tab.get("tab_id")
            m_r = relay_re.match(label)
            m_w = worker_re.match(label)
            is_issue_tab = False
            if (m_r and m_r.group(1) == issue) or (m_w and m_w.group(2) == issue):
                is_issue_tab = True
                if m_w and m_w.group(1) != "q":
                    worker_names.add(label)
            elif tab_id and tab_id in agent_tab_ids:
                is_issue_tab = True

            if is_issue_tab:
                # Confirm not explicitly under another repo
                tab_agents = [ag for ag in all_agents if ag.get("tab_id") == tab_id]
                foreign = False
                for ag in tab_agents:
                    cwd = ag.get("cwd") or ag.get("foreground_cwd") or ""
                    if cwd and not is_under_repo(cwd, repo_paths):
                        foreign = True
                        break
                if not foreign:
                    issue_tabs.append(tab)

        # Worktrees for this issue
        issue_worktrees: list[Path] = []
        if worktree_root.is_dir():
            for p in worktree_root.iterdir():
                if not p.is_dir():
                    continue
                m_r = relay_re.match(p.name)
                m_w = worker_re.match(p.name)
                m_iss = re.match(r"^issue-([0-9]+)$", p.name)
                if (m_r and m_r.group(1) == issue) or (m_w and m_w.group(2) == issue) or (m_iss and m_iss.group(1) == issue):
                    issue_worktrees.append(p)
                else:
                    # Check git branch inside worktree
                    try:
                        br_out = run_cmd(["git", "-C", str(p), "rev-parse", "--abbrev-ref", "HEAD"])
                        if br_out.returncode == 0 and br_out.stdout.strip() == f"issue-{issue}":
                            if p not in issue_worktrees:
                                issue_worktrees.append(p)
                    except Exception:
                        pass

        # Git branches
        has_local_branch = False
        chk_b = run_cmd(["git", "-C", str(repo), "rev-parse", "--verify", f"refs/heads/issue-{issue}"])
        if chk_b.returncode == 0:
            has_local_branch = True

        has_remote_branch = False
        chk_rb = run_cmd(["git", "-C", str(repo), "rev-parse", "--verify", f"refs/remotes/origin/issue-{issue}"])
        if chk_rb.returncode == 0:
            has_remote_branch = True
        if not fetch_ok and has_remote_branch:
            print(f"kept: #{issue} remote-unknown")

        relay_file = coord_dir / f"relay-{issue}.json"
        relay_data: dict = {}
        if relay_file.is_file():
            try:
                relay_data = json.loads(relay_file.read_text(encoding="utf-8"))
            except Exception:
                relay_data = {}

        # Add workers from relay_data
        workers_field = relay_data.get("workers")
        if isinstance(workers_field, dict):
            for val in workers_field.values():
                if isinstance(val, str):
                    m = worker_re.match(val)
                    if m and m.group(1) != "q":
                        worker_names.add(val)
                elif isinstance(val, dict):
                    wname = val.get("name")
                    if isinstance(wname, str):
                        m = worker_re.match(wname)
                        if m and m.group(1) != "q":
                            worker_names.add(wname)
        elif isinstance(workers_field, list):
            for item in workers_field:
                if isinstance(item, str):
                    m = worker_re.match(item)
                    if m and m.group(1) != "q":
                        worker_names.add(item)
                elif isinstance(item, dict):
                    wname = item.get("name")
                    if isinstance(wname, str):
                        m = worker_re.match(wname)
                        if m and m.group(1) != "q":
                            worker_names.add(wname)

        # If issue has no presence in this repo, ignore
        if not issue_worktrees and not has_local_branch and not has_remote_branch and not relay_file.is_file() and not issue_agents:
            continue

        # Check if any name belonging to this issue is in keep_set
        issue_names = (
            worker_names
            | {f"{prefix}-q{issue}", f"issue-{issue}", f"#{issue}", issue}
            | {t.get("label") for t in issue_tabs if t.get("label")}
            | {t.get("tab_id") for t in issue_tabs if t.get("tab_id")}
            | {ag.get("name") for ag in issue_agents if ag.get("name")}
            | {wt.name for wt in issue_worktrees}
        )
        # Under --self, the relay's own tab label (e.g. <P>-qN) is in
        # keep_set only for the tab-level keep in execute_cleanup, not for
        # the issue-level keep here.  Discard it so the issue is processed.
        is_self_issue = (self_issue is not None and self_issue == issue)
        if is_self_issue:
            issue_names.discard(f"{prefix}-q{issue}")
        if any(name in keep_set for name in issue_names):
            print(f"kept: #{issue} {keep_label(keep_set, issue_names)}")
            continue

        pid = relay_data.get("pid")
        is_running = False
        if isinstance(pid, int) and not isinstance(pid, bool):
            try:
                os.kill(pid, 0)
                is_running = True
            except OSError:
                is_running = False

        if is_running and not is_self_issue:
            print(f"kept: #{issue} running")
            continue

        judged = reclaim_judge(issue=issue, repo=repo, coord_dir=coord_dir)
        if judged.finished is None:
            ev = "gh-unavailable" if "unavailable" in (judged.evidence or "") else judged.evidence
            print(f"kept: #{issue} {ev}")
            continue

        if judged.finished is False:
            if judged.evidence == "relay-running":
                print(f"kept: #{issue} running")
                continue
            elif judged.evidence == "OPEN":
                continue
            elif judged.evidence in ("pr-not-merged", "unmerged-pr"):
                print(f"kept: #{issue} unmerged-pr")
                continue
            elif judged.evidence == "relay-pending":
                # relay file dead/unmerged: proceed to execute_cleanup where worktrees,
                # branches, and tabs are evaluated individually under shared verdicts
                # (worktrees held as not-finished; branches only deleted if no unmerged commits).
                pass
            else:
                print(f"kept: #{issue} {judged.evidence}")
                continue

        open_prs = branch_prs(issue, repo)
        if open_prs is not None and any(pr.get("state") == "OPEN" for pr in open_prs):
            print(f"kept: #{issue} open-pr")
            continue

        if registered_worktrees is None:
            print(f"kept: #{issue} worktree-unknown")
            continue
        unregistered_worktrees = [
            wt for wt in issue_worktrees if not is_registered_worktree(wt, registered_worktrees)
        ]
        if unregistered_worktrees:
            for wt in unregistered_worktrees:
                print(f"kept: worktree {wt.name} not-a-worktree")
            continue

        has_uncommitted = False
        for wt in issue_worktrees:
            st = run_cmd(["git", "-C", str(wt), "status", "--porcelain"])
            if st.stdout.strip():
                has_uncommitted = True
                break
        if has_uncommitted:
            print(f"kept: #{issue} uncommitted")
            continue

        check_agents = [ag for ag in issue_agents if not (is_self_issue and relay_re.match(ag.get("name") or ag.get("label") or ""))]
        check_tabs = [t for t in issue_tabs if not (is_self_issue and relay_re.match(t.get("label") or t.get("name") or ""))]
        if any(ag.get("agent_status") == "working" for ag in check_agents) or any(t.get("agent_status") == "working" for t in check_tabs):
            continue

        if judged.evidence == "closed-no-pr":
            has_unpushed = False
            if has_local_branch:
                if has_remote_branch:
                    cnt_res = run_cmd(["git", "-C", str(repo), "rev-list", "--count", f"origin/issue-{issue}..issue-{issue}"])
                    if cnt_res.returncode == 0 and int(cnt_res.stdout.strip()) > 0:
                        has_unpushed = True
                else:
                    cnt_res = run_cmd(["git", "-C", str(repo), "rev-list", "--count", f"origin/{target}..issue-{issue}"])
                    if cnt_res.returncode == 0 and int(cnt_res.stdout.strip()) > 0:
                        has_unpushed = True
            if has_unpushed:
                print(f"kept: #{issue} no-pr")
                continue

            remote_has_commits = False
            if has_remote_branch:
                cnt_res = run_cmd(["git", "-C", str(repo), "rev-list", "--count", f"origin/{target}..origin/issue-{issue}"])
                if cnt_res.returncode == 0 and int(cnt_res.stdout.strip()) > 0:
                    remote_has_commits = True

            execute_cleanup(
                issue=issue,
                tabs=issue_tabs,
                worktrees=issue_worktrees,
                worktree_root=worktree_root,
                has_local_branch=has_local_branch,
                has_remote_branch=has_remote_branch if not remote_has_commits else False,
                remote_known=fetch_ok,
                registered_worktrees=registered_worktrees or set(),
                relay_file=relay_file,
                workers=worker_names,
                keep_set=keep_set,
                is_self=is_self_issue,
                dry_run=dry_run,
                repo=repo,
                relay_re=relay_re,
                agents=issue_agents,
                stopped_pids=stopped_pids,
                judge=judge,
                all_panes=all_panes,
                ctx=ctx,
            )
            if remote_has_commits:
                print(f"kept: #{issue} remote-commits")
            continue

        merged_heads = list(judged.heads)
        if judged.finished is True:
            if has_local_branch and has_unmerged_commits(repo, f"issue-{issue}", target, merged_heads):
                print(f"kept: #{issue} unmerged-commits")
                continue
            if has_remote_branch and has_unmerged_commits(repo, f"origin/issue-{issue}", target, merged_heads):
                print(f"kept: #{issue} unmerged-remote-commits")
                continue

        execute_cleanup(
            issue=issue,
            tabs=issue_tabs,
            worktrees=issue_worktrees,
            worktree_root=worktree_root,
            has_local_branch=has_local_branch,
            has_remote_branch=has_remote_branch,
            remote_known=fetch_ok,
            registered_worktrees=registered_worktrees or set(),
            relay_file=relay_file,
            workers=worker_names,
            keep_set=keep_set,
            is_self=is_self_issue,
            dry_run=dry_run,
            repo=repo,
            relay_re=relay_re,
            agents=issue_agents,
            stopped_pids=stopped_pids,
            judge=judge,
            all_panes=all_panes,
            ctx=ctx,
        )
        continue

    if self_issue is None:
        sweep_orphan_worktree_processes(
            repo=repo,
            worktree_root=worktree_root,
            dry_run=dry_run,
            stopped_pids=stopped_pids,
            keep_set=keep_set,
            prefixes={prefix},
            target=default_target(repo),
        )
        reap_worktree_containers(
            prefix=prefix,
            repo=repo,
            coord_dir=coord_dir,
            dry_run=dry_run,
            worktree_root=worktree_root,
        )
        if worktree_root.is_dir():
            stop_idle_worktree_resources(
                repo=repo,
                worktree_root=worktree_root,
                coord_dir=coord_dir,
                keep_set=keep_set,
                dry_run=dry_run,
                idle_minutes=args.idle_minutes,
                stopped_pids=stopped_pids,
            )
        reap_registered_worktrees(
            judge=judge,
            repo=repo,
            dry_run=dry_run,
            stopped_pids=stopped_pids,
            skip_issues=set(sorted_issues),
            keep_set=keep_set,
            prefix=prefix,
        )
    return 0


def execute_cleanup(
    issue: str,
    tabs: list[dict],
    worktrees: list[Path],
    worktree_root: Path,
    has_local_branch: bool,
    has_remote_branch: bool,
    remote_known: bool,
    registered_worktrees: set[Path],
    relay_file: Path,
    workers: set[str],
    keep_set: set[str],
    is_self: bool,
    dry_run: bool,
    repo: Path,
    relay_re: re.Pattern,
    agents: list[dict] | None = None,
    stopped_pids: set[int] | None = None,
    judge: WorktreeJudge | None = None,
    all_panes: list[dict] | None = None,
    ctx: CloseContext | None = None,
) -> None:
    if judge is None:
        raise ValueError("execute_cleanup needs the run's WorktreeJudge (#823)")
    # Never let a name-matched directory bypass git's worktree ownership.
    for wt in worktrees:
        if not is_registered_worktree(wt, registered_worktrees):
            print(f"kept: worktree {wt.name} not-a-worktree")
            return

    if ctx is None:
        prefix = next(iter(judge.prefixes))
        ctx = build_close_context(prefix, repo, judge.coord_dir)
    if all_panes is None:
        all_panes = get_herdr_panes()

    # 1. Close tabs
    closed_tabs_set: set[str] = set()
    removed_workers: set[str] = set()
    tab_worker_map: dict[str, set[str]] = {}
    if agents:
        for ag in agents:
            ag_name = ag.get("name", "").strip()
            ag_tab_id = ag.get("tab_id")
            if ag_name in workers and ag_tab_id:
                tab_worker_map.setdefault(ag_tab_id, set()).add(ag_name)

    for tab in tabs:
        tab_id = tab.get("tab_id")
        label = tab.get("label", "").strip()
        if not tab_id or tab_id in closed_tabs_set:
            continue
        if tab_id in keep_set or label in keep_set:
            continue
        # If self cleanup, do not close relay tab
        if is_self and relay_re.match(label):
            continue
        closable, _ = evaluate_tab_close(tab, all_panes, agents or [], ctx, keep_set)
        if not closable:
            continue
        close_herdr_tab(tab_id, dry_run)
        closed_tabs_set.add(tab_id)
        print(f"{'would-remove' if dry_run else 'removed'}: tab {label or tab_id}")
        if label in workers:
            removed_workers.add(label)
        if tab_id in tab_worker_map:
            removed_workers.update(tab_worker_map[tab_id])

    action = "would-remove" if dry_run else "removed"

    # 2. Remove worktrees, each only when the shared verdict says reclaim (#823).
    # A worktree kept for any reason keeps the issue's branches and relay file (rule 11).
    if stopped_pids is None:
        stopped_pids = set()
    # The issue's leftover worker processes stop before anyone judges its worktrees.
    issue_paths = [wt for wt in worktrees if wt.name not in keep_set and str(wt) not in keep_set]
    for path in _registered_paths_of_issue(judge, repo, issue):
        if path not in issue_paths and path.name not in keep_set and str(path) not in keep_set:
            issue_paths.append(path)
    stopped_here = False
    for wt in issue_paths:
        before = set(stopped_pids)
        stop_processes_in_worktree(
            worktree_path=wt,
            worktree_root=worktree_root,
            dry_run=dry_run,
            stopped_pids=stopped_pids,
            repo=repo,
            prefixes=judge.prefixes,
            target=judge.target,
            keep_set=keep_set,
        )
        stopped_here = stopped_here or stopped_pids != before
    if stopped_here:
        judge.refresh()
    kept_worktree = False
    for wt in worktrees:
        if wt.name in keep_set or str(wt) in keep_set:
            kept_worktree = True
            continue
        if not remove_reclaimed_worktree(judge, wt, repo, worktree_root, dry_run, stopped_pids):
            kept_worktree = True
            continue
        if wt.name in workers:
            removed_workers.add(wt.name)
    for wt in issue_paths:
        if wt in worktrees:
            continue
        if not remove_reclaimed_worktree(judge, wt, repo, worktree_root, dry_run, stopped_pids):
            kept_worktree = True
    if any(wt.name in keep_set or str(wt) in keep_set for wt in worktrees):
        kept_worktree = True

    # 3. Delete local branch: only commits that no merged head and no origin ref holds (#823)
    heads = merged_heads_of(issue, repo)
    if has_local_branch and not kept_worktree:
        local = branch_verdict(f"issue-{issue}", repo, judge.target, heads, remote=False)
        if local.verdict != "reclaim":
            print(f"kept: #{issue} {local.evidence}")
        elif dry_run:
            print(f"{action}: branch issue-{issue}")
        else:
            branch_res = run_cmd(["git", "-C", str(repo), "branch", "-D", f"issue-{issue}"])
            if branch_res.returncode == 0:
                print(f"{action}: branch issue-{issue}")
            else:
                print(f"kept: branch issue-{issue} delete-failed")

    # 4. Delete remote branch, judged on its own commits (#823)
    if has_remote_branch and not kept_worktree:
        remote = branch_verdict(f"origin/issue-{issue}", repo, judge.target, heads, remote=True)
        if remote.verdict != "reclaim":
            print(f"kept: #{issue} {remote.evidence}")
        elif dry_run:
            print(f"{action}: remote-branch issue-{issue}")
        elif remote_known:
            remote_res = run_cmd(["git", "-C", str(repo), "push", "origin", "--delete", f"issue-{issue}"])
            if remote_res.returncode == 0:
                print(f"{action}: remote-branch issue-{issue}")
            else:
                print(f"kept: remote-branch issue-{issue} delete-failed")

    # 5. Delete relay file: only with the issue's branches, and only once the shared verdict says finished
    issue_finished = is_issue_finished(issue, repo, judge.coord_dir)
    if relay_file.is_file() and not kept_worktree and issue_finished:
        if not is_self:
            if not dry_run:
                try:
                    relay_file.unlink()
                except OSError:
                    pass
            print(f"{action}: relay {relay_file.name}")

    # 6. Report removed workers
    for worker in sorted(removed_workers):
        if worker in keep_set:
            continue
        print(f"{action}: worker {worker}")


def main() -> int:
    """One run: herdr pane shells are read once for all of it (#1580). Its last line is the unsure summary (#1584)."""
    global _unsure_run
    _unsure_run = UnsureRun()
    with pane_roots_round():
        code = _main()
    report_unsure_summary()
    return code


if __name__ == "__main__":
    sys.exit(main())
