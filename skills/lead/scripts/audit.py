#!/usr/bin/env python3
"""List finished or suspicious workers, processes, terminals, and containers without changing them."""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Optional


sys.path.insert(0, str(Path(__file__).resolve().parent))
from cleanup import (  # noqa: E402
    SHELL_NAMES,
    get_pane_process_info,
    is_worker_process,
    pane_roots_for,
)
from reclaim import (  # noqa: E402
    GH_TIMEOUT_SECONDS,
    _ignored_entries,
    _worktree_status,
    pane_roots_round,
    AGENT_KINDS,
    DATABASE_CONTAINER_RE,
    Decision,
    container_verdict,
    group_connections,
    is_systemd_user_manager_pid,
    port_connections,
    process_groups,
    process_records,
    process_verdict,
    TERMINAL_PREFIX_RE,
    allowed_prefixes,
    background_child_count,
    charter_prefixes,
    coord_dir_for,
    default_target,
    find_repo,
    issue_of_name,
    issue_verdict,
    lead_pane_ids,
    looks_like_numbered_label,
    non_shell_foreground,
    owner_keep_verdict,
    pane_paths,
    PaneVerdict,
    pane_verdict,
    parse_name,
    read_declaration,
    reset_verdicts,
    split_worktree_path,
    workspace_repos,
    worktree_issue,
    worktree_verdict,
    directory_verdict,
    find_main_checkout,
    charter_prefix,
    _pid,
)
from watch import screen_fingerprint  # noqa: E402


SCREEN_STALE_SECONDS = 30 * 60
SESSION_TEMP_IDLE_DAYS = 7
DOCKER_LIST_LIMIT = 10
DOCKER_DF_TIMEOUT_SECONDS = 120
DOCKER_SIZE_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*(B|kB|MB|GB|TB)$")
DOCKER_SIZE_UNITS = {"B": 1, "kB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4}
TTY_NAME_RE = re.compile(r"^(?:[A-Za-z0-9._-]+|pts/[0-9]+)$")
NAMED_CONTAINER_ISSUE_RE = re.compile(
    r"(?:^|[-_])(?:issue|fixer|implement|review|test)[-_]?([0-9]+)(?:$|[-_])",
    re.IGNORECASE,
)
HASH_CONTAINER_ISSUE_RE = re.compile(r"#([0-9]{2,})(?:$|[-_])")
ROLE_CONTAINER_ISSUE_RE = re.compile(
    r"(?:^|[-_])(?:issue|fixer|implementer|implement|impl|imp|review|test)"
    r"[-_]?[a-z]*[-_]?([0-9]{2,})(?:$|[-_])",
    re.IGNORECASE,
)
CONTAINER_PORT_RE = re.compile(
    r"(?:^|[-_:])([0-9]{2,5})(?:->|$)"
)
# Worktree judgments run this many at a time. Not a command-line flag.
WORKTREE_JUDGMENT_WORKERS = 8
# One audit run stops judging worktrees after this many seconds (#1580). A directory
# not reached is reported as 本轮未查; the next run judges it.
WORKTREE_JUDGMENT_BUDGET_SECONDS = 120

ProcessLocation = tuple[int, Optional[Path], tuple[Path, ...]]


_run_live_pids: set[int] | None = None


def reset_issue_lookups() -> None:
    """Drop issue-state results so the next audit run looks them up again."""
    reset_verdicts()


def parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def elapsed_text(seconds: float) -> str:
    total = max(0, int(seconds))
    days, remainder = divmod(total, 86400)
    hours, remainder = divmod(remainder, 3600)
    minutes, secs = divmod(remainder, 60)
    if days:
        return f"{days}d{hours:02d}h"
    if hours:
        return f"{hours}h{minutes:02d}m"
    if minutes:
        return f"{minutes}m"
    return f"{secs}s"


def command_label(command: str) -> str:
    return " ".join(command.split())[:120]


def run_command(
    args: list[str],
    cwd: Path | None = None,
    timeout: float = 30,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def herdr_json(args: list[str]) -> Any | None:
    try:
        result = run_command(["herdr", *args])
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        return None
    if isinstance(data, dict) and isinstance(data.get("result"), dict):
        return data["result"]
    return data


def list_herdr_agents() -> list[dict[str, Any]] | None:
    data = herdr_json(["agent", "list"])
    if isinstance(data, dict):
        agents = data.get("agents")
    elif isinstance(data, list):
        agents = data
    else:
        agents = None
    if not isinstance(agents, list):
        return None
    return [item for item in agents if isinstance(item, dict)]


def list_herdr_panes() -> list[dict[str, Any]] | None:
    data = herdr_json(["pane", "list"])
    if isinstance(data, dict):
        panes = data.get("panes")
    elif isinstance(data, list):
        panes = data
    else:
        panes = None
    if not isinstance(panes, list):
        return None
    return [item for item in panes if isinstance(item, dict)]


def herdr_records(args: list[str], key: str) -> list[dict[str, Any]] | None:
    data = herdr_json(args)
    if isinstance(data, dict):
        items = data.get(key)
    elif isinstance(data, list):
        items = data
    else:
        return None
    if not isinstance(items, list):
        return None
    return [item for item in items if isinstance(item, dict)]


def list_herdr_tabs() -> list[dict[str, Any]] | None:
    return herdr_records(["tab", "list"], "tabs")


def list_herdr_workspaces() -> list[dict[str, Any]] | None:
    return herdr_records(["workspace", "list"], "workspaces")


def read_pane(pane_id: str) -> str | None:
    if not pane_id:
        return None
    try:
        result = run_command(["herdr", "pane", "read", pane_id])
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout if result.returncode == 0 else None


def pane_workspace(agent: dict[str, Any]) -> str:
    workspace = str(agent.get("workspace_id") or "").strip()
    if workspace:
        return workspace
    pane_id = str(agent.get("pane_id") or "").strip()
    return pane_id.split(":", 1)[0] if ":" in pane_id else ""


def project_label(project: Path | None) -> str:
    if project is None:
        return "unknown"
    return project.name or "unknown"


def load_watch_worker(repo: Path, name: str) -> dict[str, Any]:
    path = coord_dir_for(repo) / "watch.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    workers = data.get("workers") if isinstance(data, dict) else None
    if not isinstance(workers, dict):
        return {}
    entry = workers.get(name)
    return entry if isinstance(entry, dict) else {}


def set_run_processes(processes: list[dict[str, Any]] | None) -> None:
    """Pin this run's process table: every relay pid is judged by the same listing."""
    global _run_live_pids
    _run_live_pids = live_pid_set(processes)


def issue_is_finished(issue: str, repo: Path) -> tuple[bool | None, str, list[str]]:
    """The shared verdict for one issue of one repository (reclaim.py).

    A relay pid is judged by this run's process table, so every caller in one
    run gets the same answer from the same lookup.
    """
    return issue_verdict(issue=issue, repo=repo, coord_dir=coord_dir_for(repo), alive=run_alive_predicate())


def run_alive_predicate() -> Callable[[int], bool] | None:
    live = _run_live_pids
    return None if live is None else live.__contains__


def live_pid_set(processes: list[dict[str, Any]] | None) -> set[int] | None:
    if processes is None:
        return None
    return {int(process["pid"]) for process in processes if isinstance(process.get("pid"), int)}


def cwd_records() -> dict[int, tuple[Path | None, bool]] | None:
    try:
        result = run_command(["lsof", "-d", "cwd", "-F", "pcn"])
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode not in (0, 1):
        return None
    records: dict[int, tuple[Path | None, bool]] = {}
    current_pid: int | None = None
    for line in result.stdout.splitlines():
        if not line:
            continue
        code, value = line[0], line[1:]
        if code == "p":
            try:
                current_pid = int(value)
            except ValueError:
                current_pid = None
        elif code == "n" and current_pid is not None:
            deleted = value.endswith(" (deleted)")
            if deleted:
                value = value[: -len(" (deleted)")]
            try:
                records[current_pid] = (Path(value), deleted)
            except ValueError:
                records[current_pid] = (None, deleted)
    return records


def listening_ports() -> dict[int, list[str]] | None:
    try:
        result = run_command(["lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-F", "pn"])
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode not in (0, 1):
        return None
    ports: dict[int, list[str]] = {}
    current_pid: int | None = None
    for line in result.stdout.splitlines():
        if not line:
            continue
        code, value = line[0], line[1:]
        if code == "p":
            try:
                current_pid = int(value)
            except ValueError:
                current_pid = None
        elif code == "n" and current_pid is not None:
            match = re.search(r":([0-9]+)(?:$| )", value)
            if match:
                port = match.group(1)
                if port not in ports.setdefault(current_pid, []):
                    ports[current_pid].append(port)
    return {
        pid: sorted(items, key=int)
        for pid, items in ports.items()
    }


def nested_under(path: Path, parent: Path) -> bool:
    try:
        relative = path.relative_to(parent)
    except ValueError:
        return False
    return bool(relative.parts)


def process_workspace(
    cwd: Path,
    main_checkout: Path | None,
    worktree_root: Path | None,
) -> tuple[bool, str]:
    if worktree_root is not None and nested_under(cwd, worktree_root):
        return True, cwd.relative_to(worktree_root).parts[0]
    if main_checkout is not None:
        candidates = (
            main_checkout.parent / f"{main_checkout.name}-wt",
            main_checkout / ".claude" / "worktrees",
            main_checkout.parent / ".claude" / "worktrees",
        )
        for candidate in candidates:
            if nested_under(cwd, candidate):
                return True, cwd.relative_to(candidate).parts[0]
    project, workspace = split_worktree_path(cwd)
    if project is not None:
        return True, workspace
    return False, "unknown"


def list_containers() -> list[dict[str, str]] | None:
    try:
        result = run_command(
            ["docker", "ps", "--format", "{{.ID}}\t{{.Names}}\t{{.Status}}\t{{.Ports}}"]
        )
        # -a: a stopped container with a worktree label is still a container cleanup may remove (#825).
        project_result = run_command(
            [
                "docker",
                "ps",
                "-a",
                "--format",
                "{{.ID}}|{{.Names}}"
                "|{{.Label \"com.docker.compose.project.working_dir\"}}"
                "|{{.Label \"ng.worktree\"}}",
            ]
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0 or project_result.returncode != 0:
        return None
    labels: dict[str, tuple[str, str]] = {}
    names_of: dict[str, str] = {}
    for line in project_result.stdout.splitlines():
        parts = line.split("|")
        if len(parts) >= 3:
            labels[parts[0]] = (
                parts[2],
                parts[3] if len(parts) >= 4 else "",
            )
            names_of[parts[0]] = parts[1]
    containers: list[dict[str, str]] = []
    listed_ids: set[str] = set()
    for line in result.stdout.splitlines():
        parts = line.split("\t")
        if len(parts) < 4:
            continue
        listed_ids.add(parts[0])
        project, worktree = labels.get(parts[0], ("", ""))
        containers.append(
            {
                "id": parts[0],
                "names": parts[1],
                "status": parts[2],
                "ports": parts[3],
                "project": project,
                "worktree": worktree,
            }
        )
    for container_id, (project, worktree) in labels.items():
        if container_id in listed_ids or not worktree:
            continue
        containers.append(
            {
                "id": container_id,
                "names": names_of.get(container_id, ""),
                "status": "stopped",
                "ports": "",
                "project": project,
                "worktree": worktree,
            }
        )
    return containers


def container_is_database(names: str) -> bool:
    return DATABASE_CONTAINER_RE.search(names) is not None


def container_issue(names: str, registered_prefixes: set[str]) -> str | None:
    prefix = names.split("-", 1)[0]
    if prefix not in registered_prefixes:
        return None
    if container_is_database(names):
        return None
    named = NAMED_CONTAINER_ISSUE_RE.search(names)
    if named:
        return named.group(1)
    role = ROLE_CONTAINER_ISSUE_RE.search(names)
    if role:
        return role.group(1)
    hashed = HASH_CONTAINER_ISSUE_RE.search(names)
    if hashed:
        return hashed.group(1)
    return None


def container_worktree_issue(
    worktree: Path,
    registered_prefixes: set[str],
) -> tuple[str | None, Path | None]:
    repo = find_repo(worktree)
    if repo is None:
        return None, None
    try:
        result = run_command(
            ["git", "-C", str(worktree), "branch", "--show-current"],
            cwd=worktree,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, repo
    if result.returncode != 0:
        return None, repo
    issue = worktree_issue(worktree.name, result.stdout.strip() or None, registered_prefixes)
    return issue, repo


def container_port(names: str, ports: str) -> str | None:
    match = CONTAINER_PORT_RE.search(names)
    if match:
        return match.group(1)
    match = re.search(r":([0-9]{2,5})->", ports)
    return match.group(1) if match else None


def directory_size(path: Path) -> str:
    try:
        result = run_command(["du", "-sh", str(path)])
    except (OSError, subprocess.TimeoutExpired):
        return "unknown"
    if result.returncode != 0:
        return "unknown"
    parts = result.stdout.split()
    return parts[0] if parts else "unknown"


def registered_worktrees(repo: Path) -> list[dict[str, Any]] | None:
    try:
        result = run_command(
            ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
            cwd=repo,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None

    records: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for line in [*result.stdout.splitlines(), ""]:
        if not line:
            if current:
                records.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            current = {"path": Path(value)}
        elif key == "branch":
            current["branch"] = value
        elif key == "detached":
            current["detached"] = True
        elif key == "locked":
            current["locked"] = value or True
        elif key == "prunable":
            current["prunable"] = value or True
    return records


def process_locations(
    processes: list[dict[str, Any]],
    cwd_map: dict[int, tuple[Path | None, bool]],
) -> list[ProcessLocation]:
    """Resolve every process cwd and absolute command path once per run."""
    locations: list[ProcessLocation] = []
    for process in processes:
        pid = int(process["pid"])
        cwd_info = cwd_map.get(pid)
        cwd = cwd_info[0] if cwd_info is not None else None
        resolved_cwd: Path | None = None
        if cwd is not None:
            try:
                resolved_cwd = cwd.resolve()
            except OSError:
                resolved_cwd = cwd
        try:
            parts = shlex.split(str(process.get("command") or ""))
        except ValueError:
            parts = str(process.get("command") or "").split()
        command_paths: list[Path] = []
        for part in parts:
            try:
                candidate = Path(part)
            except ValueError:
                continue
            if not candidate.is_absolute():
                continue
            try:
                resolved = candidate.resolve()
            except OSError:
                resolved = candidate
            command_paths.append(resolved)
        locations.append((pid, resolved_cwd, tuple(command_paths)))
    return locations


def process_ids_in_path(
    path: Path,
    processes: list[dict[str, Any]],
    cwd_map: dict[int, tuple[Path | None, bool]],
    locations: list[ProcessLocation] | None = None,
) -> list[int]:
    target = path.resolve()
    if locations is None:
        locations = process_locations(processes, cwd_map)
    matches: set[int] = set()
    for pid, resolved_cwd, command_paths in locations:
        if resolved_cwd is not None and (
            resolved_cwd == target or target in resolved_cwd.parents
        ):
            matches.add(pid)
            continue
        for resolved in command_paths:
            if resolved == target or target in resolved.parents:
                matches.add(pid)
                break
    return sorted(matches)


AUDIT_CACHE_FILE = "audit-cache.json"
AUDIT_CACHE_VERSION = 1


def audit_cache_path(repo: Path) -> Path:
    """The audit cache file of a repository: its coordination directory, or AUDIT_CACHE_DIR when set (#1580)."""
    override = os.environ.get("AUDIT_CACHE_DIR")
    directory = Path(override) if override else coord_dir_for(repo)
    return directory / AUDIT_CACHE_FILE


def _git_text(worktree: Path, *args: str) -> str | None:
    try:
        res = subprocess.run(
            ["git", "-C", str(worktree), *args],
            capture_output=True,
            text=True,
            timeout=GH_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = res.stdout.strip() if res.returncode == 0 else ""
    return text or None


def _mtime_ns(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


class WorktreeCache:
    """Each worktree's size, kept between audit runs (#1580).

    An entry is reused only when the worktree's HEAD, its index file, its root
    directory, and every ignored directory it listed are unchanged. Only the
    size is taken from the cache: a reused entry still runs git status and lists
    the ignored entries, so a dirty worktree or a new unrebuildable ignored file
    is judged as it is now, whatever the cache says.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.Lock()
        self.entries: dict[str, dict] = {}
        self.judged: set[str] = set()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if (
            isinstance(data, dict)
            and data.get("version") == AUDIT_CACHE_VERSION
            and isinstance(data.get("worktrees"), dict)
        ):
            self.entries = data["worktrees"]

    def observe(self, worktree: Path) -> tuple[str, Callable[[Path], tuple]]:
        """(size, status reader) for one registered worktree. A reused entry skips du; status and the ignored listing still run."""
        key = _resolved_key(worktree)
        with self.lock:
            self.judged.add(key)
            entry = self.entries.get(key)
        if entry is not None and self._unchanged(worktree, entry):

            def reuse(path: Path) -> tuple[bool, bool, list[tuple[str, bool]]]:
                # Only the size is reused. Changes and the ignored listing are read every round:
                # a new ignored file inside a tracked directory moves none of the cache keys (#1580).
                readable, dirty, _ = _worktree_status(path, include_ignored=False)
                ignored = _ignored_entries(path) if readable else None
                if ignored is None:
                    return False, False, []
                return readable, dirty, ignored

            return str(entry["size"]), reuse

        size = directory_size(worktree)
        memo: dict[str, tuple] = {}

        def fresh(path: Path) -> tuple[bool, bool, list[tuple[str, bool]]]:
            if "status" not in memo:
                memo["status"] = _worktree_status(path)
                self._store(worktree, key, size, memo["status"][2])
            return memo["status"]

        return size, fresh

    @staticmethod
    def _unchanged(worktree: Path, entry: dict) -> bool:
        head = _git_text(worktree, "rev-parse", "HEAD")
        index_text = _git_text(worktree, "rev-parse", "--git-path", "index")
        if head is None or index_text is None:
            return False
        index_path = Path(index_text)
        if not index_path.is_absolute():
            index_path = worktree / index_path
        if entry.get("head") != head or entry.get("index") != _mtime_ns(index_path):
            return False
        if entry.get("root") != _mtime_ns(worktree):
            return False
        for text, mtime in (entry.get("ignored_dirs") or {}).items():
            if _mtime_ns(worktree / text) != mtime:
                return False
        return True

    def _store(self, worktree: Path, key: str, size: str, ignored: list[tuple[str, bool]]) -> None:
        head = _git_text(worktree, "rev-parse", "HEAD")
        index_text = _git_text(worktree, "rev-parse", "--git-path", "index")
        if head is None or index_text is None:
            return
        index_path = Path(index_text)
        if not index_path.is_absolute():
            index_path = worktree / index_path
        ignored_dirs = {text: _mtime_ns(worktree / text) for text, is_dir in ignored if is_dir}
        with self.lock:
            self.entries[key] = {
                "head": head,
                "index": _mtime_ns(index_path),
                "root": _mtime_ns(worktree),
                "ignored_dirs": ignored_dirs,
                "ignored": [[text, is_dir] for text, is_dir in ignored],
                "size": size,
            }

    def save(self) -> None:
        """Write the entries: judged worktrees, and any earlier entry still on disk that this run did not reach."""
        with self.lock:
            kept = {
                key: value
                for key, value in self.entries.items()
                if key in self.judged or Path(key).exists()
            }
        if not self.path.parent.is_dir():
            return
        payload = {"version": AUDIT_CACHE_VERSION, "worktrees": kept}
        tmp = self.path.with_suffix(".json.tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            return


def _resolved_key(path: Path) -> str:
    try:
        return str(path.resolve())
    except OSError:
        return str(path)


def judge_worktree(
    path: Path,
    repo: Path,
    project: str,
    prefix: str | None,
    branch: str | None,
    locked: object,
    detached: bool,
    registered_prefixes: frozenset[str],
    processes: list[dict[str, Any]] | None,
    cwd_map: dict[int, tuple[Path | None, bool]] | None,
    locations: list[ProcessLocation] | None,
    cache: WorktreeCache | None = None,
) -> tuple[str, str]:
    """Classify one registered worktree. Missing rows never reach here.

    The rule is reclaim.worktree_verdict, the same one cleanup obeys (#823).
    ``locked`` and ``detached`` come from the same registration record and are
    read again there; they are kept in the signature for the caller.
    """
    if cache is not None and path.is_dir():
        size, status_reader = cache.observe(path)
    else:
        size, status_reader = directory_size(path), None
    common = f"object=worktree {path} project={project} size={size}"
    if not path.is_dir():
        return "unsure", f"{common} evidence=not-a-directory"

    if processes is None or cwd_map is None:
        pids: list[int] | None = None
    else:
        pids = process_ids_in_path(path, processes, cwd_map, locations)
    decision = worktree_verdict(
        path=path,
        repo=repo,
        coord_dir=coord_dir_for(repo),
        prefixes=allowed_prefixes(prefix, registered_prefixes),
        target=default_target(repo),
        pids=pids,
        alive=run_alive_predicate(),
        issue_lookup=lambda number: issue_is_finished(number, repo),
        status_reader=status_reader,
    )
    # These lines have never named the issue; keep their format (#823 review).
    unnamed = decision.evidence in {"session-temp", "locked", "not-a-directory"}
    issue_field = f" issue=#{decision.issue}" if decision.issue is not None and not unnamed else ""
    if decision.verdict == "reclaim" and decision.issue is not None:
        return "reclaim", f"{common}{issue_field} issue_state=finished evidence={decision.issue_evidence}"
    if decision.issue_state == "not-finished":
        return "in-use", f"{common}{issue_field} issue_state=not-finished evidence={decision.issue_evidence}"
    return decision.verdict, f"{common}{issue_field} evidence={decision.evidence}"


def judge_directory(
    path: Path,
    repo: Path,
    project: str,
    prefix: str | None,
    registered_prefixes: frozenset[str],
    processes: list[dict[str, Any]] | None,
    cwd_map: dict[int, tuple[Path | None, bool]] | None,
    locations: list[ProcessLocation] | None,
) -> tuple[str, str]:
    if processes is None or cwd_map is None:
        pids: list[int] | None = None
    else:
        pids = process_ids_in_path(path, processes, cwd_map, locations)
    decision = directory_verdict(
        path=path,
        repo=repo,
        coord_dir=coord_dir_for(repo),
        prefixes=allowed_prefixes(prefix, registered_prefixes),
        pids=pids,
    )
    line = (
        f"object=directory {path} project={project} "
        f"size={directory_size(path)} evidence={decision.evidence}"
    )
    return decision.verdict, line


def worktree_findings(
    repos: list[Path],
    processes: list[dict[str, Any]] | None,
    cwd_map: dict[int, tuple[Path | None, bool]] | None,
    registered_prefixes: frozenset[str] = frozenset(),
    deadline: float | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Classify registered and unregistered worktrees. ``deadline`` is a time.monotonic() value (#1580).

    A job that starts after the deadline is not judged: it is reported unsure as 本轮未查.
    """
    reclaim: list[str] = []
    in_use: list[str] = []
    unsure: list[str] = []
    seen: set[Path] = set()
    jobs: list[tuple] = []
    dir_jobs: list[tuple] = []
    caches: dict[Path, WorktreeCache] = {repo: WorktreeCache(audit_cache_path(repo)) for repo in repos}

    for repo in repos:
        prefix = charter_prefix(repo)
        records = registered_worktrees(repo)
        if records is None:
            unsure.append(
                f"worktree registrations unavailable project={project_label(repo)}"
            )
            continue
        project = project_label(repo)
        # A declaration line that may not declare anything is ignored; say so (#1578).
        for line, reason in read_declaration(repo)[1]:
            unsure.append(
                f"declaration .lead-rebuildable project={project} line ignored: {line} ({reason})"
            )
        registered_paths: set[Path] = set()
        for index, record in enumerate(records):
            path = record.get("path")
            if not isinstance(path, Path):
                continue
            try:
                resolved_path = path.resolve()
            except OSError:
                resolved_path = path
            registered_paths.add(resolved_path)
            registered_paths.add(path)
            if resolved_path in seen:
                continue
            seen.add(resolved_path)
            if index == 0:
                continue
            # A missing or prunable registration prints no size, so skip du.
            if not path.exists() or record.get("prunable"):
                evidence = "missing" if not path.exists() else "prunable"
                reclaim.append(
                    f"object=worktree-registration {path} "
                    f"project={project} evidence={evidence}"
                )
                continue
            branch = str(record.get("branch") or "").strip() or None
            jobs.append(
                (
                    path,
                    repo,
                    project,
                    prefix,
                    branch,
                    record.get("locked"),
                    bool(record.get("detached")),
                )
            )

        # Unregistered non-git directories under worktree_root (#883)
        worktree_root = repo.parent / f"{repo.name}-wt"
        if worktree_root.is_dir():
            for child in sorted(worktree_root.iterdir()):
                if child.is_symlink() or not child.is_dir():
                    continue
                try:
                    child_resolved = child.resolve()
                except OSError:
                    child_resolved = child
                if child_resolved in registered_paths or child in registered_paths:
                    continue
                dir_jobs.append(
                    (
                        child,
                        repo,
                        project,
                        prefix,
                    )
                )

    locations = (
        process_locations(processes, cwd_map)
        if processes is not None and cwd_map is not None
        else None
    )

    def out_of_time() -> bool:
        return deadline is not None and time.monotonic() >= deadline

    def run_job(job: tuple) -> tuple[str, str]:
        path, repo, project, prefix, branch, locked, detached = job
        if out_of_time():
            return "unsure", f"object=worktree {path} project={project} evidence=本轮未查"
        return judge_worktree(
            path,
            repo,
            project,
            prefix,
            branch,
            locked,
            detached,
            registered_prefixes,
            processes,
            cwd_map,
            locations,
            caches[repo],
        )

    def run_dir_job(job: tuple) -> tuple[str, str]:
        path, repo, project, prefix = job
        if out_of_time():
            return "unsure", f"object=directory {path} project={project} evidence=本轮未查"
        return judge_directory(
            path,
            repo,
            project,
            prefix,
            registered_prefixes,
            processes,
            cwd_map,
            locations,
        )

    if jobs:
        with ThreadPoolExecutor(max_workers=WORKTREE_JUDGMENT_WORKERS) as pool:
            judged = list(pool.map(run_job, jobs))
        buckets = {"reclaim": reclaim, "in-use": in_use, "unsure": unsure}
        for bucket, line in judged:
            buckets[bucket].append(line)
    for cache in caches.values():
        cache.save()

    if dir_jobs:
        with ThreadPoolExecutor(max_workers=WORKTREE_JUDGMENT_WORKERS) as pool:
            judged_dirs = list(pool.map(run_dir_job, dir_jobs))
        buckets = {"reclaim": reclaim, "in-use": in_use, "unsure": unsure}
        for bucket, line in judged_dirs:
            buckets[bucket].append(line)

    return reclaim, in_use, unsure


def worker_findings(
    prefix: str | None,
    agents: list[dict[str, Any]],
    panes: list[dict[str, Any]],
    now: datetime,
    registered_prefixes: set[str],
    lead_panes: set[str] | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Classify agent panes with the shared pane_verdict (#824); the lines keep their audit wording."""
    reclaim: list[str] = []
    in_use: list[str] = []
    unsure: list[str] = []
    names_allowed = allowed_prefixes(prefix, registered_prefixes)
    lead_set = lead_panes or set()
    # The tab label carries the issue for a worker whose own name does not (cleanup reads it too).
    pane_info = {
        str(item.get("pane_id") or ""): item
        for item in panes
    }
    for agent in sorted(agents, key=lambda item: str(item.get("name") or "")):
        name = str(agent.get("name") or "").strip()
        if not name:
            continue
        status = str(agent.get("agent_status") or agent.get("status") or "unknown").lower()
        pane_id = str(agent.get("pane_id") or "").strip()
        workspace_id = pane_workspace(agent)
        pane = pane_info.get(pane_id, {})

        cwd_raw = str(
            agent.get("cwd")
            or agent.get("foreground_cwd")
            or pane.get("foreground_cwd")
            or pane.get("cwd")
            or ""
        ).strip()
        cwd = Path(cwd_raw) if cwd_raw else None
        repo = find_repo(cwd) if cwd and cwd.exists() else None
        common = (
            f"object=worker {name} project={project_label(repo)} "
            f"workspace={workspace_id or '-'} "
            f"pane={pane_id or '-'} "
            f"tab={str(agent.get('tab_id') or pane.get('tab_id') or '-')} "
            f"cwd={cwd_raw or '-'} status={status or 'unknown'}"
        )
        stalled_common = (
            f"object=worker {name} project={project_label(repo)} "
            f"workspace={workspace_id or '-'} "
            f"pane={pane_id or '-'} "
            f"tab={str(agent.get('tab_id') or pane.get('tab_id') or '-')} "
            f"cwd={cwd_raw or '-'} status={status}"
        )

        # The stall test reads the screen; pane_verdict only reports its result.
        parsed = parse_name(name, names_allowed)
        parsed_issue = parsed.number if parsed is not None and parsed.kind in AGENT_KINDS else None
        stale = False
        if status == "working" and parsed_issue is not None and repo is not None:
            watch_entry = load_watch_worker(repo, name)
            last_changed = parse_timestamp(
                watch_entry.get("last_changed_at")
                or agent.get("last_changed_at")
                or agent.get("last_activity")
            )
            if last_changed is not None:
                unchanged = (now - last_changed).total_seconds()
                pane_text = read_pane(pane_id)
                previous_hash = watch_entry.get("screen_hash") or agent.get("screen_hash")
                current_hash = screen_fingerprint(pane_text) if pane_text is not None else None
                stale = bool(
                    unchanged >= SCREEN_STALE_SECONDS
                    and current_hash is not None
                    and current_hash == previous_hash
                )
                stalled_unchanged = elapsed_text(unchanged)

        verdict = pane_verdict(
            pane_id=pane_id,
            tab_label="",
            agent=agent,
            prefix=prefix,
            registered=registered_prefixes,
            lead_panes=lead_set,
            stalled=stale,
            repo=repo,
            coord_dir=coord_dir_for(repo) if repo is not None else None,
            alive=run_alive_predicate(),
            cwd=cwd_raw or None,
        )
        issue = f"#{verdict.issue}" if verdict.issue else None
        if verdict.verdict == "reclaim":
            if verdict.evidence == "replaced":
                reclaim.append(f"{common} issue={issue} issue_state=replaced evidence=replaced")
            elif verdict.evidence == "lead-finished":
                reclaim.append(f"{common} evidence=lead-finished")
            else:
                reclaim.append(
                    f"{common} issue={issue} issue_state=finished evidence={verdict.issue_evidence}"
                )
        elif verdict.verdict == "in-use":
            if verdict.evidence == "owner-keep":
                in_use.append(f"{common} evidence=owner-keep")
            elif verdict.evidence in {"owner-session", "lead-pane", "fast-lane"}:
                in_use.append(f"{common} owner-or-unscoped=true")
            elif verdict.evidence in {"relay-running", "relay-pending"}:
                in_use.append(f"{common} issue={issue} evidence={verdict.evidence}")
            elif verdict.evidence == "working":
                in_use.append(f"{common} issue={issue} issue_state=active evidence=status-working")
            elif verdict.issue_evidence is not None:
                in_use.append(
                    f"{common} issue={issue} issue_state=not-finished evidence={verdict.issue_evidence}"
                )
            else:
                unsure.append(f"{common} issue={issue} evidence=unknown-agent-state")
        else:
            if verdict.evidence == "other-prefix":
                # Another project's worker stays out of this audit's scope, as before #824.
                in_use.append(f"{common} owner-or-unscoped=true")
            elif verdict.evidence == "no-issue":
                if looks_like_numbered_label(prefix, name, registered_prefixes):
                    unsure.append(f"{common} evidence=no-issue")
                else:
                    in_use.append(f"{common} owner-or-unscoped=true")
            elif verdict.evidence == "stalled?=true":
                unsure.append(
                    f"{stalled_common} issue={issue} stalled?=true "
                    f"unchanged={stalled_unchanged}"
                )
            elif verdict.evidence == "repo-not-readable":
                unsure.append(f"{common} issue={issue} evidence=repo-not-readable")
            elif verdict.evidence == "keep-unreadable":
                unsure.append(f"{common} evidence=keep-unreadable")
            elif verdict.evidence == "finished-unreadable":
                unsure.append(f"{common} evidence=finished-unreadable")
            else:
                unsure.append(f"{common} issue={issue} evidence={verdict.issue_evidence or verdict.evidence}")
    return reclaim, in_use, unsure


def verdict_tail(decision: Decision) -> str:
    """The fields after the common prefix of a row, from one shared verdict (#825)."""
    if decision.issue is not None and decision.issue_state is not None:
        return f" issue=#{decision.issue} issue_state={decision.issue_state} evidence={decision.issue_evidence}"
    if decision.issue is not None:
        return f" issue=#{decision.issue} evidence={decision.evidence}"
    return f" evidence={decision.evidence}"


def process_findings(
    processes: list[dict[str, Any]],
    cwd_map: dict[int, tuple[Path | None, bool]],
    ports_map: dict[int, list[str]],
    draft_roots: list[Path] | None = None,
    keep_set: set[str] | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Rows for orphan and worker processes, judged by reclaim.process_verdict (#825, #882).

    Only processes whose parent is init (or on Linux, a systemd user manager,
    #2188) are listed. A reclaim or unsure row needs a worker process; an
    in-use row needs a listening port, as it always has.
    Detached process groups are attributed to their worktree and represented by the leader (#882).
    """
    reclaim: list[str] = []
    in_use: list[str] = []
    unsure: list[str] = []
    buckets = {"reclaim": reclaim, "in-use": in_use, "unsure": unsure}
    alive = run_alive_predicate()

    cwd_paths = {pid: info[0] for pid, info in cwd_map.items()} if cwd_map else {}
    groups = process_groups(
        processes,
        cwd_paths,
        draft_roots=draft_roots,
    )
    group_member_pids = {m["pid"] for g in groups for m in g.members}

    for group in groups:
        leader_pid = group.leader_pid
        leader = group.leader
        command = leader.get("command", "")
        parent = leader.get("ppid", 1)
        elapsed = leader.get("elapsed") or leader.get("etime", "unknown")
        leader_cwd_info = cwd_map.get(leader_pid) if cwd_map else None
        leader_cwd = leader_cwd_info[0] if leader_cwd_info else None

        all_group_pids = [m["pid"] for m in group.members]
        group_ports: list[str] = []
        for pid in all_group_pids:
            for port in ports_map.get(pid, []):
                if port not in group_ports:
                    group_ports.append(port)

        connections = group_connections(all_group_pids, ports=group_ports)

        main_checkout = find_main_checkout(group.worktree_dir) if group.worktree_dir and group.worktree_dir.exists() else None
        if main_checkout is None and group.worktree_dir is not None:
            project_path, _ = split_worktree_path(group.worktree_dir)
            if project_path is not None:
                main_checkout = project_path
        if main_checkout is None and leader_cwd is not None and leader_cwd.exists():
            main_checkout = find_main_checkout(leader_cwd)
            if main_checkout is None:
                project_path, _ = split_worktree_path(leader_cwd)
                if project_path is not None:
                    main_checkout = project_path
        worktree_root = (
            main_checkout.parent / f"{main_checkout.name}-wt"
            if main_checkout is not None
            else None
        )
        prefix = charter_prefix(main_checkout) if main_checkout is not None else None
        workspace_name = group.workspace or (group.worktree_dir.name if group.worktree_dir else "unknown")

        decision = process_verdict(
            pid=leader_pid,
            command=command,
            cwd=group.worktree_dir or leader_cwd,
            deleted=False,
            connections=connections,
            repo=main_checkout,
            worktree_root=worktree_root,
            coord_dir=coord_dir_for(main_checkout) if main_checkout is not None else None,
            prefixes={prefix} if prefix else set(),
            target=default_target(main_checkout) if main_checkout is not None else "main",
            keep_set=keep_set or set(),
            pane_roots=pane_roots_for(command),
            alive=alive,
            group_workspace=group.workspace,
            group_commands=[m.get("command", "") for m in group.members],
            ambiguous_group=group.ambiguous,
            group_pids=all_group_pids,
        )

        if decision.evidence == "outside-root":
            continue
        if decision.verdict == "in-use" and not group_ports:
            continue

        members_str = ",".join(str(m["pid"]) for m in sorted(group.members, key=lambda m: m["pid"]))
        common = (
            f"object=process {leader_pid} project={project_label(main_checkout)} "
            f"workspace={workspace_name} parent={parent} "
            f"elapsed={elapsed} port={','.join(group_ports)} "
            f"cwd={leader_cwd or 'unknown'} command={command_label(command)} "
            f"group={group.pgid} members={members_str}"
        )
        buckets[decision.verdict].append(f"{common}{verdict_tail(decision)}")

    commands_by_pid = {
        proc["pid"]: str(proc.get("command") or "")
        for proc in processes
        if isinstance(proc.get("pid"), int) and not isinstance(proc.get("pid"), bool)
    }
    systemd_parents: dict[int, bool] = {}

    for process in processes:
        pid = process["pid"]
        if pid in group_member_pids:
            continue
        parent = process["ppid"]
        if parent != 1:
            is_user_mgr = systemd_parents.get(parent)
            if is_user_mgr is None:
                is_user_mgr = is_systemd_user_manager_pid(parent, commands_by_pid)
                systemd_parents[parent] = is_user_mgr
            if not is_user_mgr:
                continue
        process_ports = ports_map.get(pid, [])
        command = process["command"]
        if not process_ports and not is_worker_process(command):
            continue
        cwd_info = cwd_map.get(pid)
        cwd, deleted = cwd_info if cwd_info is not None else (None, False)
        counts = [port_connections(port) for port in process_ports]
        connections = None if any(count is None for count in counts) else sum(counts)

        main_checkout = find_main_checkout(cwd) if cwd is not None and cwd.exists() else None
        if main_checkout is None and cwd is not None:
            project_path, _ = split_worktree_path(cwd)
            if project_path is not None:
                main_checkout = project_path
        worktree_root = (
            main_checkout.parent / f"{main_checkout.name}-wt"
            if main_checkout is not None
            else None
        )
        prefix = charter_prefix(main_checkout) if main_checkout is not None else None
        decision = process_verdict(
            pid=pid,
            command=command,
            cwd=cwd,
            deleted=deleted,
            connections=connections,
            repo=main_checkout,
            worktree_root=worktree_root,
            coord_dir=coord_dir_for(main_checkout) if main_checkout is not None else None,
            prefixes={prefix} if prefix else set(),
            target=default_target(main_checkout) if main_checkout is not None else "main",
            keep_set=keep_set or set(),
            pane_roots=pane_roots_for(command),
            alive=alive,
        )
        # A process outside every worktree root is not this audit's to list.
        if decision.evidence == "outside-root":
            continue
        if decision.verdict == "in-use" and not process_ports:
            continue
        if cwd is None:
            common = (
                f"object=process {pid} project=unknown parent={parent} "
                f"elapsed={process['elapsed']} "
                f"port={','.join(process_ports)} cwd=unknown command={command_label(command)}"
            )
        else:
            _, workspace_name = process_workspace(cwd, main_checkout, worktree_root)
            common = (
                f"object=process {pid} project={project_label(main_checkout)} "
                f"workspace={workspace_name} parent={parent} "
                f"elapsed={process['elapsed']} port={','.join(process_ports)} "
                f"cwd={cwd} command={command_label(command)}"
            )
        buckets[decision.verdict].append(f"{common}{verdict_tail(decision)}")
    return reclaim, in_use, unsure


def worker_root_of(repo: Path) -> Path:
    """A project's worker root: the <repo>-wt directory beside its main checkout (DELIVERY.md)."""
    return repo.parent / f"{repo.name}-wt"


def container_mount_sources(container_id: str) -> list[str] | None:
    """The host source of every mount of one container, or None when docker cannot say (#1581)."""
    try:
        result = run_command(
            ["docker", "inspect", "-f", "{{range .Mounts}}{{println .Source}}{{end}}", container_id]
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def missing_worker_mount(container_id: str, prefix_repos: dict[str, Path]) -> str | None:
    """The first mount source under a project's worker root whose directory is gone (#1581).

    Such a container outlived the worker that started it. The audit lists it as
    reclaim: only; cleanup still removes labelled containers alone.
    """
    sources = container_mount_sources(container_id)
    if not sources:
        return None
    roots = {os.path.realpath(worker_root_of(repo)) for repo in prefix_repos.values()}
    for source in sources:
        if not os.path.isabs(source) or os.path.exists(source):
            continue
        resolved = Path(os.path.realpath(source))
        if any(nested_under(resolved, Path(root)) for root in roots):
            return source
    return None


def unlabelled_container_row(
    container: dict[str, str],
    common: str,
    prefix_repos: dict[str, Path],
    buckets: dict[str, list[str]],
) -> None:
    """A container without ng.worktree: its name can guess an issue, never a reclaim (#825).

    The one exception (#1581): a mount source under a worker root whose directory is gone
    is a reclaim, with that path as its evidence.
    """
    names = container["names"]
    missing = missing_worker_mount(container["id"], prefix_repos)
    if missing is not None:
        buckets["reclaim"].append(f"{common} mount={missing} evidence=worker-root-missing")
        return
    if container_is_database(names):
        buckets["unsure"].append(f"{common} evidence=database-container")
        return
    issue = container_issue(names, set(prefix_repos))
    if issue is None:
        port = container_port(names, container["ports"])
        connections = port_connections(port) if port is not None else None
        if connections is None:
            buckets["unsure"].append(f"{common} port={port or '-'} connections=unavailable")
        else:
            buckets["unsure"].append(f"{common} port={port} connections={connections}")
        return
    repo = prefix_repos.get(names.split("-", 1)[0])
    if repo is None:
        finished, evidence = None, "repo-not-found"
    else:
        finished, evidence, _ = issue_is_finished(issue, repo)
    if finished is True:
        buckets["unsure"].append(f"{common} issue=#{issue} issue_state=finished evidence=unlabelled")
    elif finished is False:
        buckets["in-use"].append(f"{common} issue=#{issue} issue_state=OPEN evidence={evidence}")
    else:
        buckets["unsure"].append(f"{common} issue=#{issue} evidence={evidence}")


def container_findings(
    containers: list[dict[str, str]],
    prefix_repos: dict[str, Path],
) -> tuple[list[str], list[str], list[str]]:
    """Rows for containers, judged by reclaim.container_verdict for every labelled one (#825)."""
    reclaim: list[str] = []
    in_use: list[str] = []
    unsure: list[str] = []
    buckets = {"reclaim": reclaim, "in-use": in_use, "unsure": unsure}
    alive = run_alive_predicate()
    for container in containers:
        names = container["names"]
        uptime = container["status"]
        project_raw = container.get("project", "")
        project = Path(project_raw) if project_raw else None
        worktree_raw = container.get("worktree", "")
        worktree = Path(worktree_raw) if worktree_raw else None
        repo = find_repo(worktree) if worktree is not None else None
        if repo is None and project is not None:
            repo = find_repo(project)
        if repo is None:
            repo = prefix_repos.get(names.split("-", 1)[0])
        shown = repo or project
        common = (
            f"object=container {names} project={project_label(shown)} "
            f"uptime={uptime}"
        )
        if worktree is None:
            # Rule 0 (#859) reaches an unlabelled container too: keep.json names it by its name.
            kept = owner_keep_verdict(
                coord_dir_for(repo) if repo is not None else None,
                names=[part.strip() for part in names.split(",") if part.strip()],
                paths=(),
            )
            if kept is not None:
                buckets["in-use" if kept[0] == "in-use" else "unsure"].append(f"{common} evidence={kept[1]}")
                continue
            unlabelled_container_row(container, common, prefix_repos, buckets)
            continue
        decision = container_verdict(
            names=names,
            worktree=worktree,
            repo=repo,
            coord_dir=coord_dir_for(repo) if repo is not None else None,
            prefixes=set(prefix_repos),
            target=default_target(repo) if repo is not None else "main",
            alive=alive,
        )
        buckets[decision.verdict].append(f"{common}{verdict_tail(decision)}")
    return reclaim, in_use, unsure


def docker_output(args: list[str], timeout: float = 30) -> str | None:
    try:
        result = run_command(["docker", *args], timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout


def parse_docker_size(text: str) -> int | None:
    match = DOCKER_SIZE_RE.match(text.strip())
    if match is None:
        return None
    return round(float(match.group(1)) * DOCKER_SIZE_UNITS[match.group(2)])


def format_bytes(value: int) -> str:
    size = float(value)
    for unit in ("B", "kB", "MB", "GB"):
        if size < 1000:
            return f"{int(size)}B" if unit == "B" else f"{size:.1f}{unit}"
        size /= 1000
    return f"{size:.1f}TB"


def top_items(
    names: list[str],
    sizes: dict[str, int | None],
) -> list[str]:
    """Largest first; unknown sizes sort last, then by name."""
    ordered = sorted(names, key=lambda name: (-(sizes[name] or 0), name))
    return ordered[:DOCKER_LIST_LIMIT]


def docker_storage_findings() -> list[str]:
    """Runs on a background thread: docker system df can take tens of seconds on a busy Mac."""
    size_text = docker_output(
        ["system", "df", "-v", "--format", "{{json .Volumes}}"],
        timeout=DOCKER_DF_TIMEOUT_SECONDS,
    )
    return unused_image_findings() + unused_volume_findings(size_text)


def unused_image_findings() -> list[str]:
    rows_text = docker_output(
        ["images", "--no-trunc", "--format", "{{.ID}}|{{.Repository}}:{{.Tag}}|{{.CreatedAt}}|{{.Size}}"]
    )
    refs_text = docker_output(["ps", "-a", "--no-trunc", "--format", "{{.Image}}"])
    if rows_text is None or refs_text is None:
        return ["docker images unavailable"]
    images: dict[str, dict[str, Any]] = {}
    tag_to_id: dict[str, str] = {}
    for row in rows_text.splitlines():
        parts = row.split("|")
        if len(parts) != 4:
            continue
        image_id = parts[0].removeprefix("sha256:")
        entry = images.setdefault(
            image_id,
            {"tags": [], "created": parts[2].split(" ")[0], "size": parts[3]},
        )
        if parts[1] != "<none>:<none>":
            entry["tags"].append(parts[1])
            tag_to_id[parts[1]] = image_id
    in_use: set[str] = set()
    for ref in refs_text.splitlines():
        ref = ref.strip()
        if not ref:
            continue
        digest = ref.removeprefix("sha256:")
        if digest in images:
            in_use.add(digest)
        elif ref in tag_to_id:
            in_use.add(tag_to_id[ref])
    unused = [image_id for image_id in images if image_id not in in_use]
    sizes = {image_id: parse_docker_size(images[image_id]["size"]) for image_id in unused}
    known = [size for size in sizes.values() if size is not None]
    total = format_bytes(sum(known)) if len(known) == len(sizes) else "unavailable"
    lines = [
        f"object=images count={len(images)} unused={len(unused)} "
        f"size={total} evidence=no-container"
    ]
    for image_id in top_items(unused, sizes):
        entry = images[image_id]
        label = entry["tags"][0] if entry["tags"] else image_id[:12]
        lines.append(
            f"object=image {label} size={entry['size']} "
            f"created={entry['created']} evidence=no-container"
        )
    return lines


def unused_volume_findings(size_text: str | None) -> list[str]:
    all_text = docker_output(["volume", "ls", "--format", "{{.Name}}"])
    unused_text = docker_output(["volume", "ls", "-f", "dangling=true", "--format", "{{.Name}}"])
    if all_text is None or unused_text is None:
        return ["docker volumes unavailable"]
    all_names = [name for name in all_text.splitlines() if name.strip()]
    unused = [name for name in unused_text.splitlines() if name.strip()]
    texts: dict[str, str] = {}
    if size_text is not None:
        try:
            rows = json.loads(size_text)
        except ValueError:
            rows = []
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and "Name" in row and "Size" in row:
                texts[str(row["Name"])] = str(row["Size"])
    sizes = {
        name: parse_docker_size(texts[name]) if name in texts else None
        for name in unused
    }
    known = [size for size in sizes.values() if size is not None]
    total = format_bytes(sum(known)) if len(known) == len(sizes) else "unavailable"
    lines = [
        f"object=volumes count={len(all_names)} unused={len(unused)} "
        f"size={total} evidence=no-container"
    ]
    for name in top_items(unused, sizes):
        size = texts.get(name, "unavailable")
        lines.append(f"object=volume {name} size={size} evidence=no-container")
    return lines


def session_temp_base() -> Path:
    base = os.environ.get("AUDIT_SESSION_TEMP_DIR") or "/tmp"
    return Path(base) / f"claude-{os.getuid()}"


def session_temp_dirs(root: Path) -> list[Path]:
    """Session directories sit at <root>/<project>/<session>."""
    sessions: list[Path] = []
    try:
        projects = list(os.scandir(root))
    except OSError:
        return sessions
    for project in projects:
        if not project.is_dir(follow_symlinks=False):
            continue
        try:
            entries = list(os.scandir(project.path))
        except OSError:
            continue
        sessions.extend(
            Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False)
        )
    return sessions


def recent_session_keys(root: Path) -> set[tuple[str, str]] | None:
    """(project, session) pairs with any file or directory changed inside the idle window."""
    try:
        result = run_command(
            ["find", str(root), "-mindepth", "2", "-mtime", f"-{SESSION_TEMP_IDLE_DAYS}"]
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    prefix = f"{root}/"
    keys: set[tuple[str, str]] = set()
    for line in result.stdout.splitlines():
        if not line.startswith(prefix):
            continue
        parts = line[len(prefix):].split("/", 2)
        if len(parts) >= 2:
            keys.add((parts[0], parts[1]))
    return keys


def session_sizes(paths: list[Path]) -> dict[Path, int] | None:
    """Allocated bytes per path, from one batched du call."""
    if not paths:
        return {}
    try:
        result = run_command(["du", "-sk", *(str(path) for path in paths)])
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    sizes: dict[Path, int] = {}
    for line in result.stdout.splitlines():
        kilobytes, _, path = line.partition("\t")
        if not kilobytes.isdigit() or not path:
            return None
        sizes[Path(path)] = int(kilobytes) * 1024
    return sizes if len(sizes) == len(paths) else None


def newest_mtime(path: Path) -> float:
    """Newest modification time under path, without following symlinks."""
    try:
        newest = path.lstat().st_mtime
    except OSError:
        return 0.0
    pending = [path]
    while pending:
        current = pending.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            try:
                newest = max(newest, entry.stat(follow_symlinks=False).st_mtime)
            except OSError:
                continue
            if entry.is_dir(follow_symlinks=False):
                pending.append(entry.path)
    return newest


def session_temp_findings(
    cwd_map: dict[int, tuple[Path | None, bool]] | None,
) -> list[str]:
    root = session_temp_base().resolve()
    sessions = session_temp_dirs(root)
    if not sessions:
        return ["object=session-temps count=0 stale=0 size=0B evidence=idle-7d"]
    if cwd_map is None:
        return [
            f"object=session-temps count={len(sessions)} stale=unknown "
            "size=unknown evidence=process-unavailable"
        ]
    recent = recent_session_keys(root)
    if recent is None:
        return [
            f"object=session-temps count={len(sessions)} stale=unknown "
            "size=unknown evidence=scan-unavailable"
        ]
    cwds = [cwd for cwd, _ in cwd_map.values() if cwd is not None]
    candidates = [
        session
        for session in sessions
        if (session.parent.name, session.name) not in recent
        and not any(cwd == session or nested_under(cwd, session) for cwd in cwds)
    ]
    sizes = session_sizes(candidates)
    if sizes is None:
        return [
            f"object=session-temps count={len(sessions)} stale={len(candidates)} "
            "size=unknown evidence=idle-7d"
        ]
    now = time.time()
    lines = [
        f"object=session-temps count={len(sessions)} stale={len(candidates)} "
        f"size={format_bytes(sum(sizes.values()))} evidence=idle-7d"
    ]
    largest = sorted(candidates, key=lambda session: (-sizes[session], str(session)))
    for session in largest[:DOCKER_LIST_LIMIT]:
        idle_days = int((now - newest_mtime(session)) // 86400)
        lines.append(
            f"object=session-temp {session} size={format_bytes(sizes[session])} "
            f"idle_days={idle_days} evidence=idle-7d"
        )
    return lines


def foreground_process_name(proc: dict[str, Any]) -> str:
    name = os.path.basename(str(proc.get("name") or "").strip())
    if name:
        return name
    argv0 = os.path.basename(str(proc.get("argv0") or "").strip())
    return argv0 or "unknown"


def terminal_repo(pane: dict[str, Any]) -> Path | None:
    """The repo a terminal pane belongs to, read from its cwd like terminal_project; None when unknown."""
    raw = str(pane.get("foreground_cwd") or pane.get("cwd") or "").strip()
    if not raw:
        return None
    path = Path(raw)
    try:
        exists = path.exists()
    except OSError:
        exists = False
    return find_repo(path) if exists else None


def terminal_project(pane: dict[str, Any]) -> str:
    """Repo name from foreground_cwd, then cwd. Missing paths stay unknown."""
    raw = str(pane.get("foreground_cwd") or pane.get("cwd") or "").strip()
    if not raw:
        return "unknown"
    path = Path(raw)
    try:
        exists = path.exists()
    except OSError:
        exists = False
    if not exists:
        return "unknown"
    return project_label(find_repo(path))


def shell_tty_map(shell_pids: list[int]) -> dict[int, str]:
    if not shell_pids:
        return {}
    try:
        result = run_command(
            ["ps", "-o", "pid=,tty=", "-p", ",".join(str(pid) for pid in shell_pids)]
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if result.returncode != 0:
        return {}
    found: dict[int, str] = {}
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        tty = parts[1]
        if tty in {"-", "?", "??"} or TTY_NAME_RE.fullmatch(tty) is None:
            continue
        found[pid] = tty
    return found


def idle_fields(tty: str | None, now: float) -> tuple[str, str]:
    if not tty:
        return "unknown", "unknown"
    try:
        stat = os.stat("/dev/" + tty)
    except OSError:
        return "unknown", "unknown"
    seconds = max(0, int(now - max(stat.st_atime, stat.st_mtime)))
    return elapsed_text(seconds), str(seconds)


def quoted_value(value: object) -> str:
    return shlex.quote(str(value))


def format_terminal_line(pane_id: str, fields: dict[str, str]) -> str:
    keys = (
        "name",
        "tab",
        "workspace",
        "workspace_name",
        "project",
        "prefix",
        "registered",
        "fg",
        "bg",
        "last_cmd",
        "idle",
        "idle_s",
        "tab_panes",
        "evidence",
    )
    parts = ["object=terminal", quoted_value(pane_id)]
    parts.extend(f"{key}={quoted_value(fields[key])}" for key in keys)
    return " ".join(parts)


def terminal_findings(
    panes: list[dict[str, Any]],
    processes: list[dict[str, Any]] | None,
    registered_prefixes: set[str],
    lead_panes: set[str],
    only_prefix: str | None,
) -> tuple[list[str], list[str], list[str]]:
    """Classify panes that have no agent. Idle time is display-only."""
    agentless = [pane for pane in panes if "agent" not in pane]
    if not agentless:
        return [], [], []

    tabs = list_herdr_tabs()
    workspaces = list_herdr_workspaces()
    tab_by_id: dict[str, dict[str, Any]] = {}
    if tabs is not None:
        for tab in tabs:
            tab_id = str(tab.get("tab_id") or "").strip()
            if tab_id:
                tab_by_id[tab_id] = tab
    workspace_names: dict[str, str] = {}
    if workspaces is not None:
        for item in workspaces:
            workspace_id = str(item.get("workspace_id") or "").strip()
            if workspace_id:
                workspace_names[workspace_id] = str(item.get("label") or "").strip() or "-"

    prepared: list[tuple[dict[str, Any], str, dict[str, Any] | None, int | None]] = []
    shell_pids: list[int] = []
    seen_pids: set[int] = set()
    for pane in agentless:
        pane_id = str(pane.get("pane_id") or "").strip()
        pinfo: dict[str, Any] | None = None
        if pane_id:
            try:
                loaded = get_pane_process_info(pane_id)
            except OSError:
                loaded = None
            if isinstance(loaded, dict):
                pinfo = loaded
        shell_pid = _pid(pinfo.get("shell_pid")) if pinfo is not None else None
        if shell_pid is not None and shell_pid not in seen_pids:
            seen_pids.add(shell_pid)
            shell_pids.append(shell_pid)
        prepared.append((pane, pane_id, pinfo, shell_pid))

    tty_by_pid = shell_tty_map(shell_pids)
    now = time.time()
    reclaim: list[str] = []
    in_use: list[str] = []
    unsure: list[str] = []
    for pane, pane_id, pinfo, shell_pid in prepared:
        tab_id = str(pane.get("tab_id") or "").strip() or "-"
        tab = tab_by_id.get(tab_id) if tab_id != "-" else None
        if tab is None:
            label = "-"
            pane_count: int | None = None
        else:
            label = str(tab.get("label") or tab.get("name") or "").strip() or "-"
            raw_count = tab.get("pane_count")
            pane_count = raw_count if isinstance(raw_count, int) and not isinstance(raw_count, bool) else None
        prefix_match = TERMINAL_PREFIX_RE.match(label)
        raw_prefix = prefix_match.group(1) if prefix_match is not None else ""
        if (
            only_prefix is not None
            and raw_prefix in registered_prefixes
            and raw_prefix != only_prefix
        ):
            continue

        workspace_id = str(pane.get("workspace_id") or "").strip()
        if not workspace_id and ":" in pane_id:
            workspace_id = pane_id.split(":", 1)[0]
        if not workspace_id:
            workspace_id = "-"

        if pinfo is None:
            fg = "unknown"
            bg_count = None
            last_cmd = "unknown"
            idle, idle_s = "unknown", "unknown"
            active: list[dict[str, Any]] = []
        else:
            active = non_shell_foreground(pinfo)
            fg = foreground_process_name(active[0]) if active else "none"
            last_cmd = "running" if active else "ended"
            bg_count = background_child_count(shell_pid, pinfo, processes)
            idle, idle_s = idle_fields(
                tty_by_pid.get(shell_pid) if shell_pid is not None else None,
                now,
            )

        # Rule 0 (#859) first: the terminal's project is read from its own cwd.
        term_repo = terminal_repo(pane)
        kept = owner_keep_verdict(
            coord_dir_for(term_repo) if term_repo is not None else None,
            names=(label,),
            paths=pane_paths(None, pane.get("foreground_cwd") or pane.get("cwd")),
        )
        verdict = PaneVerdict(*kept) if kept is not None else pane_verdict(
            pane_id=pane_id,
            tab_label=label,
            agent=None,
            prefix=None,
            registered=registered_prefixes,
            lead_panes=lead_panes,
            pane_count=pane_count,
            pinfo=pinfo,
            background=bg_count,
            repo=term_repo,
            coord_dir=coord_dir_for(term_repo) if term_repo is not None else None,
            alive=run_alive_predicate(),
        )
        group, evidence = verdict.verdict, verdict.evidence

        line = format_terminal_line(
            pane_id or "-",
            {
                "name": label,
                "tab": tab_id,
                "workspace": workspace_id,
                "workspace_name": workspace_names.get(workspace_id, "-"),
                "project": terminal_project(pane),
                "prefix": raw_prefix or "-",
                "registered": "yes" if raw_prefix in registered_prefixes else "no",
                "fg": fg,
                "bg": "unknown" if bg_count is None else str(bg_count),
                "last_cmd": last_cmd,
                "idle": idle,
                "idle_s": idle_s,
                "tab_panes": "unknown" if pane_count is None else str(pane_count),
                "evidence": evidence,
            },
        )
        {"reclaim": reclaim, "in-use": in_use, "unsure": unsure}[group].append(line)
    return reclaim, in_use, unsure


def _main() -> int:
    parser = argparse.ArgumentParser(description="Read-only resource audit.")
    parser.add_argument(
        "--prefix",
        default=None,
        help="Optional worker prefix; default discovers every project prefix.",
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
    now = datetime.now(timezone.utc)

    reset_issue_lookups()
    workspace = workspace_repos(Path.cwd())
    prefixes = charter_prefixes(workspace)
    # Only a charter registers a prefix; --prefix narrows the scope and never registers one.
    registered_now = set(prefixes)
    processes = process_records()
    set_run_processes(processes)
    cwd_map = cwd_records()

    # Storage and session temps already fill the pool of 2. Worktree judgment
    # starts on its own thread so it overlaps those scans instead of waiting.
    worktree_runner = ThreadPoolExecutor(max_workers=1)
    background = ThreadPoolExecutor(max_workers=2)
    try:
        worktree_job = worktree_runner.submit(
            worktree_findings,
            workspace,
            processes,
            cwd_map,
            frozenset(prefixes),
            deadline=time.monotonic() + WORKTREE_JUDGMENT_BUDGET_SECONDS,
        )
        storage_job = background.submit(docker_storage_findings)
        agents = list_herdr_agents()
        panes = list_herdr_panes() or []
        reclaim: list[str] = []
        in_use: list[str] = []
        unsure: list[str] = []

        if agents is None:
            unsure.append("herdr unavailable")
        else:
            worker_reclaim, worker_in_use, worker_unsure = worker_findings(
                args.prefix,
                agents,
                panes,
                now,
                registered_now,
                lead_pane_ids(workspace),
            )
            reclaim.extend(worker_reclaim)
            in_use.extend(worker_in_use)
            unsure.extend(worker_unsure)

        term_reclaim, term_in_use, term_unsure = terminal_findings(
            panes,
            processes,
            registered_now,
            lead_pane_ids(workspace),
            args.prefix,
        )
        reclaim.extend(term_reclaim)
        in_use.extend(term_in_use)
        unsure.extend(term_unsure)

        session_job = background.submit(session_temp_findings, cwd_map)
        ports_map = listening_ports()
        if processes is None:
            unsure.append("ps unavailable")
        elif cwd_map is None:
            unsure.append("lsof cwd unavailable")
        elif ports_map is None:
            unsure.append("lsof ports unavailable")
        else:
            proc_reclaim, proc_in_use, proc_unsure = process_findings(
                processes,
                cwd_map,
                ports_map,
                draft_roots=[args.draft_root] if args.draft_root else None,
            )
            reclaim.extend(proc_reclaim)
            in_use.extend(proc_in_use)
            unsure.extend(proc_unsure)

        containers = list_containers()
        if containers is None:
            unsure.append("docker unavailable")
        else:
            container_reclaim, container_in_use, container_unsure = container_findings(
                containers,
                prefixes,
            )
            reclaim.extend(container_reclaim)
            in_use.extend(container_in_use)
            unsure.extend(container_unsure)
            unsure.extend(storage_job.result())

        unsure.extend(session_job.result())

        worktree_reclaim, worktree_in_use, worktree_unsure = worktree_job.result()
        reclaim.extend(worktree_reclaim)
        in_use.extend(worktree_in_use)
        unsure.extend(worktree_unsure)

        for group, entries in (
            ("reclaim", reclaim),
            ("in-use", in_use),
            ("unsure", unsure),
        ):
            for entry in sorted(entries):
                print(f"{group}: {entry}")
        return 0
    finally:
        background.shutdown(wait=True)
        worktree_runner.shutdown(wait=True)


def main() -> int:
    """One run: herdr pane shells are read once for all of it (#1580)."""
    with pane_roots_round():
        return _main()


if __name__ == "__main__":
    sys.exit(main())
