"""Fail tests that try to open, move, write or delete anything in the real state directory or the real cache."""

import functools
import os
import pwd
import shutil
import sqlite3
import sys
import threading
import urllib.parse
import urllib.request
from pathlib import Path

try:
    from . import _isolation
except ImportError:
    import _isolation


REAL_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)
REAL_STATE_ROOT = (REAL_HOME / ".local" / "state" / "orcboard").resolve()
REAL_CACHE_ROOT = (REAL_HOME / ".cache" / "orcboard").resolve()

_REAL_CONNECT = sqlite3.connect
_REAL_RENAME = os.rename
_REAL_REPLACE = os.replace
_REAL_MOVE = shutil.move


def _extract_path(target) -> Path | None:
    if target is None:
        return None
    if isinstance(target, os.PathLike):
        target = os.fspath(target)
    if isinstance(target, bytes):
        target = os.fsdecode(target)
    if not isinstance(target, str):
        return None

    s = target.strip()
    if not s or s == ":memory:":
        return None

    if s.startswith("file:"):
        sp = urllib.parse.urlsplit(s)
        if sp.scheme == "file":
            query_params = urllib.parse.parse_qs(sp.query)
            if query_params.get("mode") == ["memory"]:
                return None
            raw_path = urllib.parse.unquote(sp.path)
            path_str = urllib.request.url2pathname(raw_path)
            if not path_str or path_str == ":memory:":
                return None
            return Path(path_str)

    return Path(s)


def _is_relative_to(child: Path, parent: Path) -> bool:
    try:
        return child == parent or child.is_relative_to(parent)
    except Exception:
        return False


def check_real_state_path(target):
    p = _extract_path(target)
    if p is None:
        return

    root_path = Path(REAL_STATE_ROOT).expanduser()
    root_resolved = root_path.resolve()

    try:
        resolved = p.expanduser().resolve()
    except Exception:
        resolved = p.expanduser().absolute()

    norm = Path(os.path.abspath(os.path.expanduser(p)))

    if _is_relative_to(resolved, root_resolved) or _is_relative_to(norm, root_path):
        raise _isolation.guard_hit(f"测试打开了真实状态目录里的库：{resolved}")


@functools.wraps(_REAL_CONNECT)
def guarded_connect(*args, **kwargs):
    db_target = args[0] if args else kwargs.get("database")
    if db_target is not None:
        check_real_state_path(db_target)
    return _REAL_CONNECT(*args, **kwargs)


guarded_connect._orcboard_state_guard = True
guarded_connect.original = _REAL_CONNECT


def _extract_src_dst(args, kwargs):
    src = args[0] if len(args) > 0 else kwargs.get("src")
    dst = args[1] if len(args) > 1 else kwargs.get("dst")
    return src, dst


@functools.wraps(_REAL_RENAME)
def guarded_rename(*args, **kwargs):
    src, dst = _extract_src_dst(args, kwargs)
    if src is not None:
        check_real_state_path(src)
    if dst is not None:
        check_real_state_path(dst)
    return _REAL_RENAME(*args, **kwargs)


guarded_rename._orcboard_state_guard = True
guarded_rename.original = _REAL_RENAME


@functools.wraps(_REAL_REPLACE)
def guarded_replace(*args, **kwargs):
    src, dst = _extract_src_dst(args, kwargs)
    if src is not None:
        check_real_state_path(src)
    if dst is not None:
        check_real_state_path(dst)
    return _REAL_REPLACE(*args, **kwargs)


guarded_replace._orcboard_state_guard = True
guarded_replace.original = _REAL_REPLACE


@functools.wraps(_REAL_MOVE)
def guarded_move(*args, **kwargs):
    src, dst = _extract_src_dst(args, kwargs)
    if src is not None:
        check_real_state_path(src)
    if dst is not None:
        check_real_state_path(dst)
    return _REAL_MOVE(*args, **kwargs)


guarded_move._orcboard_state_guard = True
guarded_move.original = _REAL_MOVE


_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_TRUNC | os.O_EXCL
_in_hook = threading.local()
_audit = {"added": False, "on": False}


def _root_holding(path):
    """The real root (state or cache) `path` is in, or None. The roots are read at call time, like REAL_STATE_ROOT
    always was, so a test can point them at a temporary copy."""
    try:
        norm = Path(os.path.abspath(os.path.expanduser(path)))
        resolved = norm.resolve()
    except (OSError, ValueError, RuntimeError):
        return None, None
    for label, root in (("真实状态目录", REAL_STATE_ROOT), ("真实缓存目录", REAL_CACHE_ROOT)):
        root_path = Path(root).expanduser()
        if _is_relative_to(resolved, root_path.resolve()) or _is_relative_to(norm, root_path):
            return label, resolved
    return None, None


def _check_write(path, dir_fd, verb):
    if isinstance(path, int) or path is None:
        return
    if isinstance(path, os.PathLike):
        path = os.fspath(path)
    if isinstance(path, bytes):
        path = os.fsdecode(path)
    if not isinstance(path, str) or not path:
        return
    if dir_fd is not None and not os.path.isabs(path):
        return  # relative to an open directory (shutil.rmtree's inner steps): the rmtree itself was checked
    label, resolved = _root_holding(path)
    if label:
        raise _isolation.guard_hit(f"测试{verb}了{label}里的文件：{resolved}")


def _audit_hook(event, args):
    """Writes and deletes (#1866): open for writing (builtins.open, io.open, os.open, Path.write_*, touch),
    os.remove / os.unlink / Path.unlink, os.rmdir, shutil.rmtree. Raised before the system call, so the file is
    left as it was; reading stays allowed."""
    if not _audit["on"] or getattr(_in_hook, "busy", False):
        return
    if event == "open":
        path, mode, flags = args
        writing = (isinstance(flags, int) and flags & _WRITE_FLAGS) or (
            isinstance(mode, str) and any(char in mode for char in "wax+"))
        if not writing:
            return
        verb, dir_fd = "写", None
    elif event in ("os.remove", "os.rmdir", "shutil.rmtree"):
        path, dir_fd = args[0], args[1]
        verb = "删"
    else:
        return
    _in_hook.busy = True
    try:
        _check_write(path, dir_fd, verb)
    finally:
        _in_hook.busy = False


def install():
    if not _audit["added"]:
        sys.addaudithook(_audit_hook)
        _audit["added"] = True
    _audit["on"] = True
    if not getattr(sqlite3.connect, "_orcboard_state_guard", False):
        sqlite3.connect = guarded_connect
    if not getattr(os.rename, "_orcboard_state_guard", False):
        os.rename = guarded_rename
    if not getattr(os.replace, "_orcboard_state_guard", False):
        os.replace = guarded_replace
    if not getattr(shutil.move, "_orcboard_state_guard", False):
        shutil.move = guarded_move


def uninstall():
    _audit["on"] = False  # an audit hook cannot be removed, only switched off
    if getattr(sqlite3.connect, "_orcboard_state_guard", False):
        sqlite3.connect = _REAL_CONNECT
    if getattr(os.rename, "_orcboard_state_guard", False):
        os.rename = _REAL_RENAME
    if getattr(os.replace, "_orcboard_state_guard", False):
        os.replace = _REAL_REPLACE
    if getattr(shutil.move, "_orcboard_state_guard", False):
        shutil.move = _REAL_MOVE
