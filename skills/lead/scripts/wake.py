#!/usr/bin/env python3
"""Run the lead's wake routine and print only lines that need action."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
from typing import Callable


SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import _product  # noqa: E402
from orc.base import terminal  # noqa: E402
import owed  # noqa: E402
SKILL_DIR = SCRIPT_DIR.parent
ROLES_SCRIPT = SCRIPT_DIR / "roles.py"
POOL_ACCOUNT = "account-pool"
def _default_pool_script() -> Path:
    res = _product.find_pool_script_resolution(skill_dir=SKILL_DIR)
    return res.path if res.path is not None else res.candidates[0]


DEFAULT_POOL_SCRIPT = _default_pool_script()
RELAY_STATE_PATTERN = re.compile(r"^relay-(\d+)\.json$")
POOL_FRESH_SECONDS = 30 * 60
STALE_BEHIND_MIN = 20
FORWARDED_TICKET_PREFIXES = {
    "startable:",
    "merge:",
    "order:",
    "missing:",
    "review-needed:",
}


def run_command(
    command: list[str], env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(command, capture_output=True, text=True, env=env)
    except OSError as error:
        return subprocess.CompletedProcess(command, 127, "", str(error))


def command_lines(result: subprocess.CompletedProcess[str]) -> list[str]:
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def command_error(name: str, result: subprocess.CompletedProcess[str]) -> str | None:
    if result.returncode == 0:
        return None
    raw = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
    return f"error: {name} {raw.splitlines()[0].strip()}"


def ticket_gate_lines(coord_dir: Path, prefix: str) -> tuple[list[str], list[str]]:
    lines: list[str] = []
    errors: list[str] = []
    gate = run_command(
        [
            sys.executable,
            str(SCRIPT_DIR / "ticket-gate.py"),
            "--prefix",
            prefix,
            "--coord-dir",
            str(coord_dir),
        ]
    )
    for line in command_lines(gate):
        if any(
            line.startswith(prefix_name) for prefix_name in FORWARDED_TICKET_PREFIXES
        ):
            lines.append(line)
    error = command_error("ticket-gate", gate)
    if error:
        errors.append(error)
    return lines, errors


def read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def version_lines(coord_dir: Path) -> tuple[list[str], list[str]]:
    content = run_command(
        ["sh", str(SKILL_DIR / "scripts" / "skill-version.sh")]
    )
    hooks = run_command(
        ["sh", str(SKILL_DIR / "scripts" / "skill-version.sh"), "--entry"]
    )
    if content.returncode != 0 or hooks.returncode != 0:
        failed = content if content.returncode != 0 else hooks
        return [], [command_error("version", failed) or "error: version failed"]

    content_hash = content.stdout.strip()
    hooks_hash = hooks.stdout.strip()
    content_baseline = read_text(coord_dir / "skill-baseline")
    hooks_baseline = read_text(coord_dir / "skill-hooks-baseline")
    lines: list[str] = []
    # No delivered marker (repository run): there is no version to compare.
    if content_hash and content_hash != "unknown":
        if (
            not content_baseline
            or not hooks_baseline
            or content_hash != content_baseline
        ):
            lines.append(f"version: content-changed {content_hash}")
    # Only a known frontmatter hash is compared, and only against an existing baseline.
    if hooks_hash and hooks_hash != "unknown" and hooks_baseline:
        if hooks_hash != hooks_baseline:
            lines.append(f"version: hooks-changed {hooks_hash}")
    return lines, []


def has_open_relay(coord_dir: Path) -> bool:
    """Whether a relay state file exists that has not reached `merged`.

    An unreadable state file counts as open.
    """
    if not coord_dir.is_dir():
        return False
    for path in coord_dir.iterdir():
        if not (RELAY_STATE_PATTERN.fullmatch(path.name) and path.is_file()):
            continue
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return True
        step = state.get("step") if isinstance(state, dict) else None
        if str(step or "") != "merged":
            return True
    return False


def prefixed_workers(prefix: str) -> tuple[list[str], list[str]]:
    """Names of this workspace's workers whose name starts with the prefix.

    Mirrors the filter in watch.py: inside a workspace, only that
    workspace's agents count.
    """
    try:
        snap = terminal.snapshot()
    except terminal.TerminalError as exc:
        raw = str(exc).strip() or "failed"
        return [], [f"error: watch herdr {raw.splitlines()[0].strip()}"]
    data = snap.get("agents", []) if isinstance(snap, dict) else None
    if not isinstance(data, list):
        return [], ["error: watch herdr agent list did not print JSON"]
    workspaces = snap.get("workspaces") if isinstance(snap, dict) and isinstance(snap.get("workspaces"), list) else []
    workspace_id = (terminal.current_place() or "").strip()
    allowed_workspaces = (
        terminal.matching_places(workspace_id, workspaces=workspaces) if workspace_id else set()
    )
    names: list[str] = []
    for agent in data:
        if not isinstance(agent, dict):
            continue
        name = str(agent.get("name") or agent.get("label") or "").strip()
        if not name.startswith(f"{prefix}-"):
            continue
        if workspace_id:
            agent_ws = str(agent.get("workspace_id") or "").strip()
            pane = str(agent.get("pane_id") or "").strip()
            tab = str(agent.get("tab_id") or "").strip()
            if (
                agent_ws not in allowed_workspaces
                and not pane.startswith(f"{workspace_id}:")
                and not tab.startswith(f"{workspace_id}:")
            ):
                continue
        names.append(name)
    return names, []


def option_value(tokens: list[str], option: str) -> str | None:
    for index, token in enumerate(tokens):
        if token == option and index + 1 < len(tokens):
            return tokens[index + 1]
        if token.startswith(f"{option}="):
            return token[len(option) + 1 :]
    return None


def watch_is_running(commands: list[str], prefix: str, coord_dir: Path) -> bool:
    """Whether a watch.py process runs with this prefix and this coordination directory."""
    wanted = coord_dir.resolve()
    for command in commands:
        try:
            tokens = shlex.split(command)
        except ValueError:
            tokens = command.split()
        if not any(Path(token).name == "watch.py" for token in tokens):
            continue
        if option_value(tokens, "--prefix") != prefix:
            continue
        value = option_value(tokens, "--coord-dir")
        if value and Path(value).expanduser().resolve() == wanted:
            return True
    return False


def watch_lines(coord_dir: Path, prefix: str) -> tuple[list[str], list[str]]:
    """Print `watch: not running` when this project has work but no watch.py watches it.

    Silent when the watchdog runs or the project has no open relay and no worker
    of this prefix. A failed read is an `error: watch ...` line, never silence.
    """
    workers, errors = prefixed_workers(prefix)
    if not workers and not has_open_relay(coord_dir):
        return [], errors
    processes = run_command(["ps", "-ax", "-o", "command="])
    error = command_error("watch", processes)
    if error:
        return [], [*errors, error]
    if watch_is_running(command_lines(processes), prefix, coord_dir):
        return [], errors
    return ["watch: not running"], errors


def pool_script_resolution() -> _product.SkillResolution:
    return _product.find_pool_script_resolution(skill_dir=SKILL_DIR)


def pool_script() -> Path:
    res = pool_script_resolution()
    if res.path is not None:
        return res.path
    return res.candidates[0]


def pool_state_dir() -> Path:
    override = os.environ.get("ACCOUNT_POOL_STATE_DIR")
    return (
        Path(override).expanduser()
        if override
        else Path.home() / ".local" / "state" / "account-pool"
    )


def parse_ledger_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def ledger_needs_refresh(path: Path, now: datetime) -> bool:
    refreshed_at: datetime | None = None
    try:
        ledger = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        ledger = {}
    quotas = ledger.get("quotas") if isinstance(ledger, dict) else None
    if isinstance(quotas, dict):
        timestamps = [
            parsed
            for quota in quotas.values()
            if isinstance(quota, dict)
            for parsed in [parse_ledger_time(quota.get("updated_at"))]
            if parsed is not None
        ]
        if timestamps:
            refreshed_at = max(timestamps)
    try:
        modified = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    except OSError:
        return True
    if refreshed_at is None:
        refreshed_at = modified
    return (now - refreshed_at).total_seconds() > POOL_FRESH_SECONDS


def load_role_table() -> tuple[object, dict] | None:
    """The effective role table and roles.py's module, or None when unreadable.

    Reads the table through roles.py's own loader, so the machine overlay is
    merged the same way every other lead command merges it.
    """
    try:
        spec = importlib.util.spec_from_file_location("lead_roles", ROLES_SCRIPT)
        if spec is None or spec.loader is None:
            return None
        roles = importlib.util.module_from_spec(spec)
        sys.modules["lead_roles"] = roles
        try:
            spec.loader.exec_module(roles)
        except BaseException:
            sys.modules.pop("lead_roles", None)
            raise
        table, _ = roles.valid_table(roles.get_default_table_path())
    except Exception:
        return None
    if not isinstance(table, dict):
        return None
    return roles, table


def role_table_uses_pool() -> bool | None:
    """Whether any role's primary or fallback, at any risk, uses the pool.

    Returns None when the table cannot be read; the caller then keeps refreshing.
    """
    loaded = load_role_table()
    if loaded is None:
        return None
    roles, table = loaded
    definitions = table.get("roles")
    if not isinstance(definitions, dict):
        return None
    for definition in definitions.values():
        if not isinstance(definition, dict):
            continue
        selections = [definition] + [
            roles.risk_definition(definition, risk) for risk in roles.RISK_LEVELS
        ]
        for selection in selections:
            if selection.get("pool") == POOL_ACCOUNT:
                return True
            for item in selection.get("fallback") or []:
                if isinstance(item, dict) and item.get("pool") == POOL_ACCOUNT:
                    return True
    return False


def pool_lines(now: datetime) -> tuple[list[str], list[str]]:
    refresh_lines, refresh_errors = pool_refresh(now)
    return refresh_lines + last_pick_lines(now), refresh_errors


def pool_refresh(now: datetime) -> tuple[list[str], list[str]]:
    ledger = pool_state_dir() / "ledger.json"
    if not ledger_needs_refresh(ledger, now):
        return [], []
    if role_table_uses_pool() is False:
        return [], []
    result = run_command([sys.executable, str(pool_script()), "refresh"])
    lines = [
        line for line in command_lines(result) if line.startswith("owner:")
    ]
    error = command_error("pool", result)
    if error:
        return lines, [error]
    elif result.stderr.strip():
        return lines, [
            f"error: pool {result.stderr.strip().splitlines()[0]}"
        ]
    return lines, []


def local_time_text(value: object) -> str:
    parsed = parse_ledger_time(value)
    if parsed is None:
        return ""
    return parsed.astimezone().strftime("%m-%d %H:%M")


def list_text(value: object) -> str:
    """An accounts field as text: a comma-separated string, or a list of account numbers."""
    if isinstance(value, list):
        return ",".join(str(item).strip() for item in value if str(item).strip())
    if isinstance(value, str):
        return value.strip()
    return ""


def last_pick_lines(now: datetime) -> list[str]:
    """One `pool:` line when the last pick ran out, failed, or skipped accounts.

    Reads only `last_pick` from the ledger that account-pool writes, never the
    keychain. Shown only for a pick within two hours, and only when the role
    table has a role that uses the pool.
    """
    try:
        ledger = json.loads((pool_state_dir() / "ledger.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    pick = ledger.get("last_pick") if isinstance(ledger, dict) else None
    if not isinstance(pick, dict):
        return []
    at = parse_ledger_time(pick.get("at"))
    if at is None or abs(now - at) > timedelta(hours=2):
        return []
    if role_table_uses_pool() is not True:
        return []
    result = pick.get("result")
    accounts = list_text(pick.get("accounts")) or "-"
    if result == "exhausted":
        text = "全部号已到 90%，写代码退到 Haiku"
        earliest = local_time_text(pick.get("earliest"))
        if earliest:
            text += f"；最早 {earliest} 恢复"
        return [f"pool: {text}"]
    if result == "error":
        if pick.get("detail") == "keychain-locked":
            return [
                f"pool: 切号失败，钥匙串锁着（号 {accounts}），写代码退到 Haiku；"
                "请 Owner 解锁钥匙串"
            ]
        reason = str(pick.get("reason") or "unknown")
        return [f"pool: 挑号失败 reason={reason} 号 {accounts}，写代码退到 Haiku"]
    if result == "ok":
        skipped: list[str] = []
        for failure in pick.get("failures") or []:
            if not isinstance(failure, dict):
                continue
            if failure.get("reason") not in ("switch-failed", "model-missing"):
                continue
            item = f"{failure.get('account')}:{failure.get('reason')}"
            if item not in skipped:
                skipped.append(item)
        if not skipped:
            return []
        account = list_text(pick.get("account")) or "?"
        return [f"pool: 已用 {account} 号；跳过 {', '.join(skipped)}"]
    return []


def cleanup_lines(
    prefix: str, repo: str, coord_dir: Path
) -> tuple[list[str], list[str]]:
    command = [
        sys.executable,
        str(SCRIPT_DIR / "cleanup.py"),
        "--prefix",
        prefix,
        "--repo",
        repo,
        "--coord-dir",
        str(coord_dir),
        "--close-finished",
        "--yes",
    ]
    result = run_command(command)
    lines = [
        line
        for line in command_lines(result)
        if line.startswith("closed:")
    ]
    error = command_error("cleanup", result)
    if error:
        lines.append(error)
    return lines, []


def new_ticket_lines(coord_dir: Path) -> tuple[list[str], list[str]]:
    result = run_command(
        [
            sys.executable,
            str(SCRIPT_DIR / "ticket-gate.py"),
            "--new",
            "--coord-dir",
            str(coord_dir),
        ]
    )
    lines = [
        line for line in command_lines(result) if line.startswith("new:")
    ]
    error = command_error("ticket-gate --new", result)
    return lines, [error] if error else []


LEDGER_FORWARDED_PREFIXES = (
    "confirm-due:",
    "request-bad:",
    "request-missing:",
    "question-unlinked:",
    "error:",
)


def ledger_lines(coord_dir: Path) -> tuple[list[str], list[str]]:
    """Forward the confirmation lines `ledger.py sync` prints; its own failure becomes an error line."""
    result = run_command(
        [sys.executable, str(SCRIPT_DIR / "ledger.py"), "sync", "--coord-dir", str(coord_dir)]
    )
    lines = [
        line
        for line in command_lines(result)
        if line.startswith(LEDGER_FORWARDED_PREFIXES)
    ]
    if result.returncode != 0 and not any(line.startswith("error:") for line in lines):
        error = command_error("ledger", result)
        if error:
            lines.append(error)
    return lines, []


def repo_root() -> str:
    result = run_command(["git", "rev-parse", "--show-toplevel"])
    if result.returncode == 0 and result.stdout.strip():
        return result.stdout.strip()
    return str(Path.cwd())


def git_output(repo: str, *args: str) -> subprocess.CompletedProcess[str]:
    return run_command(["git", "-C", repo, *args])


def is_main_checkout(repo: str) -> bool:
    git_dir = git_output(repo, "rev-parse", "--path-format=absolute", "--git-dir")
    common_dir = git_output(
        repo, "rev-parse", "--path-format=absolute", "--git-common-dir"
    )
    if git_dir.returncode != 0 or common_dir.returncode != 0:
        return False
    return git_dir.stdout.strip() == common_dir.stdout.strip()


def checkout_stale_reason(repo: str, target: str) -> str | None:
    """Return why the checkout cannot fast-forward, or None when it can."""
    branch = git_output(repo, "symbolic-ref", "--short", "-q", "HEAD")
    if branch.returncode != 0 or branch.stdout.strip() != target:
        return f"not-on-{target}"
    status = git_output(repo, "status", "--porcelain")
    if status.returncode != 0 or status.stdout.strip():
        return "dirty"
    ancestor = git_output(
        repo, "merge-base", "--is-ancestor", "HEAD", f"origin/{target}"
    )
    if ancestor.returncode != 0:
        return "diverged"
    return None


def checkout_lines(repo: str, target: str) -> tuple[list[str], list[str]]:
    """Fast-forward a clean main checkout on the target branch; otherwise report it.

    Silent when the checkout is a linked worktree, when the fetch fails, or
    when it is not behind. Only `merge --ff-only` moves the checkout.
    """
    if not is_main_checkout(repo):
        return [], []
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    fetched = run_command(["git", "-C", repo, "fetch", "--quiet", "origin", target], env)
    if fetched.returncode != 0:
        return [], []
    counted = git_output(repo, "rev-list", "--count", f"HEAD..origin/{target}")
    if counted.returncode != 0 or not counted.stdout.strip().isdigit():
        return [], []
    behind = int(counted.stdout.strip())
    if behind == 0:
        return [], []
    old = git_output(repo, "rev-parse", "--short=7", "HEAD").stdout.strip()
    reason = checkout_stale_reason(repo, target)
    if reason is None:
        merged = git_output(repo, "merge", "--ff-only", "--quiet", f"origin/{target}")
        if merged.returncode == 0:
            new = git_output(repo, "rev-parse", "--short=7", "HEAD").stdout.strip()
            return [f"ff: {old}..{new}"], []
        reason = "ff-failed"
    if behind < STALE_BEHIND_MIN:
        return [], []
    return [
        f"stale: main-checkout behind origin/{target} by {behind} commits ({reason})"
    ], []


def owed_lines(coord_dir: Path, now: datetime) -> tuple[list[str], list[str]]:
    try:
        return owed.overdue_lines(coord_dir, now=now, reconcile=True), []
    except Exception as exc:
        msg = str(exc).splitlines()[0] if str(exc).splitlines() else repr(exc)
        return [], [f"error: owed {msg}"]


def wake(
    coord_dir: Path,
    prefix: str,
    now: datetime | None = None,
    target: str = "main",
) -> list[str]:
    now = owed.current_time(now)
    lines: list[str] = []
    stages: list[Callable[[], tuple[list[str], list[str]]]] = [
        lambda: owed_lines(coord_dir, now),
        lambda: ticket_gate_lines(coord_dir, prefix),
        lambda: version_lines(coord_dir),
        lambda: watch_lines(coord_dir, prefix),
        lambda: pool_lines(now),
        lambda: ledger_lines(coord_dir),
        lambda: cleanup_lines(prefix, repo_root(), coord_dir),
        lambda: checkout_lines(repo_root(), target),
        lambda: new_ticket_lines(coord_dir),
    ]
    for stage in stages:
        stage_lines, stage_errors = stage()
        lines.extend(stage_lines)
        lines.extend(stage_errors)
    return lines or ["wake: nothing"]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run the lead's wake routine."
    )
    parser.add_argument("--prefix", required=True, help="Worker prefix (e.g. ab)")
    parser.add_argument(
        "--coord-dir",
        required=True,
        help="Lead coordination directory",
    )
    parser.add_argument(
        "--target",
        default="main",
        help="Branch the main checkout fast-forwards to when clean (default: main)",
    )
    args = parser.parse_args()
    coord_dir = Path(args.coord_dir).expanduser().resolve()
    for line in wake(coord_dir, args.prefix, target=args.target):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
