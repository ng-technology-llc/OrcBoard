"""Readonly mode switch, command whitelist and startup checks (#714).

When ORCBOARD_READONLY=1 is set, the instance is strictly read-only:
no mutations to herdr/terminal panes, no model calls, no remote access,
no writing state, and all POST requests are refused.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from common import lead_paths  # noqa: E402

ENABLED: bool = os.environ.get("ORCBOARD_READONLY") == "1"
AUDIT_SCRIPT: Path = lead_paths.audit_script_path(repo_dir=_REPO_ROOT)  # copy-ok: 路径名
ROLES_SCRIPT_DEFAULT: Path = lead_paths.roles_script_path(repo_dir=_REPO_ROOT)  # copy-ok: 路径名


def _allowed_roots() -> tuple[Path, ...]:
    return lead_paths.allowed_script_roots(repo_dir=_REPO_ROOT)


def _get_audit_scripts() -> tuple[Path, ...]:
    return _valid_builtin_targets(str(lead_paths.AUDIT_REL), lead_paths.ENV_AUDIT_PY)


def _get_roles_scripts() -> tuple[Path, ...]:
    return _valid_builtin_targets(str(lead_paths.ROLES_REL), lead_paths.ENV_ROLES_PY)


def _valid_builtin_targets(relpath: str, env_var: str) -> tuple[Path, ...]:
    roots = _allowed_roots()
    env_val = os.environ.get(env_var, "").strip()
    if env_val:
        validated = lead_paths.validate_script_override(env_val, roots=roots)
        return (validated,) if validated is not None else ()
    targets: list[Path] = []
    for cand in lead_paths.builtin_candidate_paths(lead_paths.SKILL_LEAD, relpath, repo_dir=_REPO_ROOT):
        validated = lead_paths.validate_script_override(cand, roots=roots)
        if validated is not None and validated not in targets:
            targets.append(validated)
    return tuple(targets)


class ReadOnlyRefused(OSError):
    """Raised when an execution or mutation is refused in read-only mode."""


# Command whitelist table with source references (#714, #731).
# Format: (name, description, source_ref)
WHITELIST_RULES = [
    ("herdr api snapshot", "Read snapshot of all agents", "orc/base/_herdr.py"),
    ("herdr agent read|list|get", "Read agent outputs, list or get info", "orc/base/_herdr.py, resources.py:1723, :2311, :2558"),
    ("herdr pane list|process-info|read", "查询窗格信息与进程", "resources.py:2370, :2388, watcher.py:228, orc/base/_herdr.py"),  # copy-ok: 命令名
    ("herdr tab get|list", "Inspect tab info or list tabs", "resources.py:2590"),
    ("hc ls|get|read|events|machine ls|server status", "Read hc terminal state, event stream, and outputs", "orc/base/_hc.py"),
    ("git -C <dir> status", "Read working tree status", "watcher.py:584, resources.py:2517, :2686"),
    ("git -C <dir> diff", "Read diff", "watcher.py:587"),
    ("git -C <dir> diff-tree", "Read commit diff tree", "resources.py:2022"),
    ("git -C <dir> rev-parse", "Resolve git refs or directories", "watcher.py:588, :601, :702, resources.py各处"),
    ("git -C <dir> rev-list", "Query commit history or counts", "resources.py:2002, :2015, :2351"),
    ("git -C <dir> log", "Read commit log messages", "resources.py:2025, :2357"),
    ("git -C <dir> merge-base", "Check commit ancestry", "resources.py:1996, :2032, :2710, :2728"),
    ("git -C <dir> cat-file", "Check commit or object existence", "resources.py:2010, :2724"),
    ("git -C <dir> remote get-url", "Read remote URL", "watcher.py:746"),
    ("git -C <dir> worktree list", "List worktrees", "resources.py:1759, :1761, :2570"),
    ("git -C <dir> branch --show-current", "Read current branch", "resources.py:2375, :2379, :2863"),
    ("gh issue list|view", "Read GitHub issues", "watcher.py:328-355, :753, server.py:995"),
    ("gh pr list|view", "Read GitHub pull requests", "watcher.py:755, resources.py:2515"),
    ("gh run list|view", "Read GitHub Actions workflow runs", "ci_queue.py各处"),
    ("gh api (GET only, no mutations)", "Read GitHub REST API without modifying state", "watcher.py:312, ci_queue.py:730"),
    ("ps", "Inspect process table", "act/window.py, resources.py:1898, :2680"),
    ("lsof", "Inspect open ports or files", "watcher.py:152-242, resources.py:1898"),
    ("pgrep", "Locate process IDs", "watcher.py:152-242, resources.py:2680"),
    ("docker container inspect", "Read container labels and configuration", "resources.py:2795"),
    ("python3 audit.py", "Run lead audit script to inspect reclaimable resources", "resources.py:2558"),  # copy-ok: 脚本名
    ("python3 roles.py show|history --json", "读领队技能里生效的角色模型表", "roles_view.py:183"),  # copy-ok: 脚本名
    ("python3 roles.py now --json", "读领队技能算出的此刻会用谁", "collect/roles_now.py"),  # copy-ok: 脚本名
    ("nice -n <prio> <cmd>", "Run command with adjusted niceness", "resources.py:800, :3087"),
]


def is_allowed(argv: list[str] | tuple[str, ...]) -> bool:
    """Return True if argv matches the strict read-only whitelist."""
    if not argv:
        return False

    prog = Path(str(argv[0])).name

    if prog == "nice":
        idx = 1
        if idx < len(argv) and argv[idx] == "-n":
            idx += 2
        elif idx < len(argv) and argv[idx].startswith("-") and (argv[idx][1:].isdigit() or (argv[idx][1:2] == "-" and argv[idx][2:].isdigit())):
            idx += 1
        return is_allowed(argv[idx:])

    if prog in ("python", "python3") or Path(str(argv[0])).resolve() == Path(sys.executable).resolve():
        roots = _allowed_roots()
        if len(argv) == 2:
            candidate = lead_paths.validate_script_override(str(argv[1]), roots=roots)
            return candidate is not None and candidate in _get_audit_scripts()
        if len(argv) >= 3:
            candidate = lead_paths.validate_script_override(str(argv[1]), roots=roots)
            if candidate is not None and candidate in _get_roles_scripts():
                sub = list(argv[2:])
                if sub in (["show", "--json"], ["now", "--json"]):
                    return True
                if len(sub) == 4 and sub[:3] == ["history", "--json", "--limit"] and sub[3].isdigit():
                    return True
        return False

    if prog == "herdr":
        if len(argv) >= 2 and argv[1] == "--machine":
            # `herdr --machine <label> <sub…>` (#2612): the same reads as locally, on a remote Herdr.
            if len(argv) < 4:
                return False
            argv = [argv[0], *argv[3:]]
        if len(argv) < 2:
            return False
        sub1 = argv[1]
        if sub1 == "machine":
            return len(argv) >= 3 and argv[2] == "list"  # `herdr machine list` (#2612); add/remove stay refused
        if sub1 == "api":
            return len(argv) >= 3 and argv[2] == "snapshot"
        if sub1 == "agent":
            return len(argv) >= 3 and argv[2] in ("read", "list", "get")
        if sub1 == "pane":
            return len(argv) >= 3 and argv[2] in ("list", "process-info", "read")
        if sub1 == "tab":
            return len(argv) >= 3 and argv[2] in ("get", "list")
        return False

    if prog == "hc":
        if len(argv) < 2:
            return False
        sub1 = argv[1]
        if sub1 in ("ls", "get", "read", "events"):
            return True
        if sub1 == "machine":
            return len(argv) >= 3 and argv[2] == "ls"
        if sub1 == "server":
            return len(argv) >= 3 and argv[2] == "status"
        return False

    if prog == "git":
        # All allowed git calls in orcboard require -C <dir>
        if len(argv) < 4 or argv[1] != "-C":
            return False
        sub = argv[3:]
        cmd = sub[0]
        if cmd in ("status", "diff", "diff-tree", "rev-parse", "rev-list", "log", "merge-base", "cat-file"):
            return True
        if cmd == "remote":
            return len(sub) >= 2 and sub[1] == "get-url"
        if cmd == "worktree":
            return len(sub) >= 2 and sub[1] == "list"
        if cmd == "branch":
            return len(sub) >= 2 and sub[1] == "--show-current"
        return False

    if prog == "gh":
        if len(argv) < 2:
            return False
        sub1 = argv[1]
        if sub1 in ("issue", "pr", "run"):
            return len(argv) >= 3 and argv[2] in ("list", "view")
        if sub1 == "api":
            # Must not have mutation flags or non-GET methods
            rest = argv[2:]
            i = 0
            while i < len(rest):
                arg = rest[i]
                if arg in ("-f", "-F", "--field", "--raw-field", "--input") or \
                   arg.startswith(("-f", "-F", "--field=", "--raw-field=", "--input=")):
                    return False
                if arg in ("-X", "--method"):
                    if i + 1 >= len(rest) or rest[i + 1].upper() != "GET":
                        return False
                    i += 1
                elif arg.startswith("-X") and len(arg) > 2:
                    if arg[2:].upper() != "GET":
                        return False
                elif arg.startswith("--method="):
                    if arg.split("=", 1)[1].upper() != "GET":
                        return False
                i += 1
            return True
        return False

    if prog in ("ps", "lsof", "pgrep"):
        return True

    if prog == "docker":
        return len(argv) >= 3 and argv[1] == "container" and argv[2] == "inspect"

    return False


def _command_key(argv: list[str] | tuple[str, ...]) -> str:
    """Format `<command> <subcommand>` for log messages and deduplication."""
    if not argv:
        return "empty"
    prog = Path(str(argv[0])).name
    if prog == "nice":
        idx = 1
        if idx < len(argv) and argv[idx] == "-n":
            idx += 2
        elif idx < len(argv) and argv[idx].startswith("-") and (argv[idx][1:].isdigit() or (argv[idx][1:2] == "-" and argv[idx][2:].isdigit())):
            idx += 1
        return _command_key(argv[idx:])
    if (prog in ("python", "python3") or Path(str(argv[0])).resolve() == Path(sys.executable).resolve()) and len(argv) >= 2:
        return f"python3 {Path(str(argv[1])).name}"
    if prog == "docker" and len(argv) >= 3:
        return f"docker {argv[1]} {argv[2]}"
    if prog == "git" and len(argv) >= 4 and argv[1] == "-C":
        sub = argv[3]
        if len(argv) >= 5 and sub in ("worktree", "branch", "remote"):
            sub = f"{sub} {argv[4]}"
        return f"git {sub}"
    if prog == "herdr" and len(argv) >= 2 and argv[1] == "--machine":
        # Named without the machine: the same remote command on another machine is logged once (#2612).
        return " ".join(["herdr --machine", *argv[3:5]])
    if prog == "herdr" and len(argv) >= 3:
        return f"herdr {argv[1]} {argv[2]}"
    if prog == "hc" and len(argv) >= 3 and argv[1] in ("machine", "server"):
        return f"hc {argv[1]} {argv[2]}"
    if len(argv) >= 2:
        return f"{prog} {argv[1]}"
    return prog


_last_refused: dict[str, float] = {}


def check_exec(argv: list[str] | tuple[str, ...]) -> None:
    """Raise ReadOnlyRefused if argv is not allowed under read-only mode."""
    if not ENABLED:
        return
    if is_allowed(argv):
        return

    key = _command_key(argv)
    now = time.time()
    last = _last_refused.get(key, 0.0)
    if now - last >= 60.0:
        _last_refused[key] = now
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} readonly: refused {key}", flush=True)

    raise ReadOnlyRefused(f"readonly: refused {key}")


def guard_runner(runner):
    """Wrap a subprocess runner to enforce command whitelist in read-only mode."""
    if not callable(runner):
        return runner

    def _guarded_runner(args, *a, **kw):
        if ENABLED:
            check_exec(args)
        return runner(args, *a, **kw)

    return _guarded_runner


def guard_kill(kill=None):
    """Wrap a kill function to refuse non-zero signals in read-only mode."""
    kill_fn = kill or os.kill

    def _guarded_kill(pid: int, sig: int):
        if ENABLED and sig != 0:
            key = f"kill {sig}"
            now = time.time()
            last = _last_refused.get(key, 0.0)
            if now - last >= 60.0:
                _last_refused[key] = now
                print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} readonly: refused {key}", flush=True)
            raise ReadOnlyRefused(f"readonly: refused {key}")
        return kill_fn(pid, sig)

    return _guarded_kill


def startup_problems(env: dict[str, str] | None = None) -> list[str]:
    """Verify preconditions before starting in read-only mode.

    Returns a list of problem descriptions; empty if all checks pass.
    """
    if env is None:
        env = os.environ
    problems: list[str] = []

    # 1. ORCBOARD_STATE 有值，且解析后不在 ~/.local/state/orcboard/ 下
    state_val = env.get("ORCBOARD_STATE")
    real_state_dir = Path("~/.local/state/orcboard").expanduser().resolve()
    if not state_val:
        problems.append("ORCBOARD_STATE 未设置，指向线上目录")
    else:
        state_path = Path(state_val).expanduser().resolve()
        try:
            state_path.relative_to(real_state_dir)
            problems.append(f"ORCBOARD_STATE ({state_path}) 指向线上目录 ({real_state_dir})")
        except ValueError:
            pass

    # 2. ORCBOARD_REMOTE_CONFIG 有值，不是默认的 ~/.config/orcboard/remote.json，
    #    且这个文件不存在或 devices 为空
    remote_val = env.get("ORCBOARD_REMOTE_CONFIG")
    default_remote = Path("~/.config/orcboard/remote.json").expanduser().resolve()
    if not remote_val:
        problems.append("ORCBOARD_REMOTE_CONFIG 未设置，使用默认远程配置")
    else:
        remote_path = Path(remote_val).expanduser().resolve()
        if remote_path == default_remote:
            problems.append(f"ORCBOARD_REMOTE_CONFIG ({remote_path}) 指向默认远程配置")
        elif remote_path.exists():
            try:
                raw = json.loads(remote_path.read_text(encoding="utf-8"))
                devices = raw.get("devices") if isinstance(raw, dict) else None
                if devices:
                    problems.append(f"ORCBOARD_REMOTE_CONFIG ({remote_path}) 中的 devices 非空")
            except Exception as exc:
                problems.append(f"ORCBOARD_REMOTE_CONFIG 无法解析: {exc}")

    # 3. ORCBOARD_PORT 有值且不是 7788
    port_val = env.get("ORCBOARD_PORT")
    if not port_val:
        problems.append("ORCBOARD_PORT 未设置，默认端口为 7788")
    elif port_val.strip() == "7788":
        problems.append("ORCBOARD_PORT 不能为 7788")

    # 4. 副本里的 state.json（存在时）：auto_notify 键存在且 enabled 为 false
    if state_val:
        state_file = Path(state_val).expanduser()
        if state_file.is_file():
            try:
                state_data = json.loads(state_file.read_text(encoding="utf-8"))
                if not isinstance(state_data, dict):
                    problems.append("state.json 格式错误，不是对象")
                else:
                    if "auto_notify" not in state_data:
                        problems.append("state.json 缺少 auto_notify 键")
                    else:
                        auto_notify = state_data["auto_notify"]
                        if not isinstance(auto_notify, dict) or auto_notify.get("enabled") is not False:
                            problems.append("state.json 的 auto_notify 未关闭 (enabled 应为 false)")
            except Exception as exc:
                problems.append(f"state.json 无法读取或解析: {exc}")

    # 5. 副本里的 board.db（存在时）：库文件在副本目录里，不在线上目录；发件箱是空的（#872）
    if state_val:
        db_file = Path(state_val).expanduser().resolve().parent / "board.db"
        if db_file.exists():
            try:
                db_file.relative_to(real_state_dir)
                problems.append(f"board.db ({db_file}) 指向线上目录 ({real_state_dir})")
            except ValueError:
                pass
            if _outbox_rows(db_file):
                problems.append("board.db 的发件箱不为空")

    return problems


def _outbox_rows(db_file):
    """How many rows the outbox of this database file holds; 0 when it has no outbox table or cannot be read."""
    import sqlite3
    try:
        conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
        try:
            return conn.execute("SELECT count(*) FROM outbox").fetchone()[0]
        finally:
            conn.close()
    except sqlite3.Error:
        return 0


if __name__ == "__main__":
    raw_args = sys.argv[1:]
    if raw_args and raw_args[0] == "check":
        raw_args = raw_args[1:]
    sys.exit(0 if is_allowed(raw_args) else 1)
