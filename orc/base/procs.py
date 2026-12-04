"""底座：认进程。"""

import shlex
from pathlib import Path

SHELL_NAMES = frozenset({
    "bash",
    "zsh",
    "sh",
    "fish",
    "-zsh",
    "-bash",
    "-sh",
    "csh",
    "tcsh",
})

WORKER_PROCESS_NAMES = frozenset({
    "python",
    "node",
    "npm",
    "npx",
    "pnpm",
    "bun",
    "deno",
    "vite",
    "workerd",
    "wrangler",
    "esbuild",
    "sh",
    "bash",
    "zsh",
    "tail",
    "sleep",
    "grep",
    "ugrep",
    "egrep",
    "fgrep",
    "playwright",
    "chrome",
    "chromium",
    "google-chrome",
    "chrome-headless-shell",
    "headless_shell",
})


def worker_name(command_line: str) -> str:
    """Return the worker executable name, including paths with spaces."""
    try:
        parts = shlex.split(command_line)
    except ValueError:
        parts = command_line.split()
    if not parts:
        return ""
    executable = parts[0].strip("\"'")
    name = Path(executable).name.lower()
    if is_worker_name(name):
        return name
    if not executable.startswith("/"):
        return ""

    # A macOS app executable path can contain spaces. Extend only through
    # that leading path, never through later arguments.
    candidate = executable
    for part in parts[1:]:
        if part.startswith(("/", "-")):
            break
        candidate = f"{candidate} {part}"
        if ".app/Contents/MacOS/" not in candidate:
            continue
        name = Path(candidate).name.lower()
        if is_worker_name(name):
            return name
    return ""


def is_worker_name(name: str) -> bool:
    return bool(name) and (
        name in WORKER_PROCESS_NAMES
        or name.startswith(("python", "chrome", "chromium"))
        or name.startswith("google chrome")
    )


def is_worker_process(command_line: str) -> bool:
    return bool(worker_name(command_line))


def process_info_dict(info) -> dict:
    """将 terminal.ProcInfo 转回 herdr 原样字典。

    这是过渡期给按 herdr 原样字典读进程信息的老代码用的，下一批换掉调用方后删。
    """
    return {
        "shell_pid": info.shell_pid,
        "foreground_processes": [
            {"pid": p.pid, "name": p.name, "argv": list(p.argv), "cwd": p.cwd}
            for p in info.foreground
        ],
    }
