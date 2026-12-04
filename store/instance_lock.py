"""Per-state-directory advisory file lock for writable OrcBoard server instances."""

import fcntl
import os
from pathlib import Path

LOCK_NAME = "server.lock"

_held: int | None = None


class Busy(Exception):
    """Raised when another writable OrcBoard instance already holds the directory lock."""

    def __init__(self, directory: Path | str, holder_pid: int | None):
        self.directory = Path(directory)
        self.holder_pid = holder_pid
        super().__init__(f"state directory busy: {self.directory} (pid {holder_pid})")


def _read_holder_pid(fd: int) -> int | None:
    """Read the holder PID recorded in the lock file, or None when absent or unreadable."""
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 64)
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return None
        pid = int(text.splitlines()[0].strip())
        return pid if pid > 0 else None
    except (OSError, ValueError):
        return None


def acquire(directory: Path | str) -> int:
    """Acquire an exclusive non-blocking flock on `directory / LOCK_NAME` and record our PID.

    The returned descriptor keeps Python's default non-inheritable flag (`O_CLOEXEC`),
    so child processes spawned by the server do not inherit the lock and the kernel
    releases it automatically as soon as the server process exits.
    """
    global _held
    target_dir = Path(directory)
    target_dir.mkdir(parents=True, exist_ok=True)
    lock_path = target_dir / LOCK_NAME
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        holder_pid = _read_holder_pid(fd)
        os.close(fd)
        raise Busy(target_dir, holder_pid) from None
    except BaseException:
        os.close(fd)
        raise

    try:
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        payload = f"{os.getpid()}\n".encode("ascii")
        written = 0
        while written < len(payload):
            written += os.write(fd, payload[written:])
    except BaseException:
        os.close(fd)
        raise

    _held = fd
    return fd


def release() -> None:
    """Release the held lock descriptor; intended for tests only."""
    global _held
    fd = _held
    _held = None
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass


def refusal_lines(busy: Busy) -> list[str]:
    """Return two user-facing lines explaining why startup refused the busy directory."""
    pid_text = str(busy.holder_pid) if busy.holder_pid is not None else "未知"
    return [
        f"这份数据（{busy.directory}）已经有一个看板进程在用（pid {pid_text}），这次不启动。",
        "要另起一份看看板，照 docs/readonly.md 第 3 节做一份只读副本，换个端口起。",
    ]
