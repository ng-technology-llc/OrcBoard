"""测试里起程序的唯一入口。

`run` 给子进程的环境从零拼，不继承测试进程的：测试进程里的 `HERDR_*`、`LEAD_*`、git 钩子设的变量和
`PATH` 里的其他目录都不会漏进被测程序。要往子进程里传什么，经 `env` 明说；要往 `PATH` 前面加目录，经
`path_first`；要让子进程按名字找到一个假程序，用 `install_fake`。

这个模块不改 `os.environ`，也不往检出里写文件。
"""

import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple

from . import clock

# 检出的根目录。
CHECKOUT = Path(__file__).resolve().parents[2]

_FAKE_BIN = CHECKOUT / "tools" / "fake-bin"
_SYSTEM_PATH = ("/usr/local/bin", "/usr/bin", "/bin")

# `tests/_isolation.py` 的 `isolate_runtime` 给测试进程设的变量，照传给子进程。那边再加变量，这里跟着加。
_FROM_ISOLATION = ("ORCBOARD_NO_RAISE", "ORCBOARD_FAKE_BIN_LOG", "ORCBOARD_TEST_HOME", "ORCBOARD_STATE")

# CI 上没有全局 git 身份时 `git commit` 以 128 退出。
_GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "test",
    "GIT_COMMITTER_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
}

# 名字里带这些词的变量会被 `tests/_isolation.py` 从测试进程里删掉，假程序的状态变量不能叫这种名字。
_SECRET_WORDS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "AUTH")


class Done(NamedTuple):
    """一次运行的结果。"""

    code: int
    out: str
    err: str


class _Fake(NamedTuple):
    directory: Path
    state_env: str
    state: str


# 已装的假程序，照装的先后。一直有效到 clear_fakes()。
_fakes = []


def _path():
    parts = [str(fake.directory) for fake in _fakes]
    parts.append(str(_FAKE_BIN))
    # 子进程里按名字起 python3 的地方要找到测试用的同一个解释器；CI 装的解释器不在系统目录里。
    parts.append(str(Path(sys.executable).parent))
    parts.extend(_SYSTEM_PATH)
    return parts


def _fake_states():
    return {fake.state_env: fake.state for fake in _fakes}


def fake_env():
    """`run` 会给子进程的 `PATH` 和各假程序的状态变量。

    给在测试进程里起程序的地方用：`mock.patch.dict(os.environ, fake_env())`。
    """
    return {"PATH": os.pathsep.join(_path()), **_fake_states()}


def _child_env(env, path_first):
    if env and "PATH" in env:
        raise ValueError("run 的 env 不许给 PATH：要往前加目录用 path_first")
    child = {
        "PATH": os.pathsep.join([os.fspath(part) for part in path_first] + _path()),
        "HOME": os.environ["HOME"],
        "LANG": "C.UTF-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "ORCBOARD_HOME": str(CHECKOUT),
        **_GIT_IDENTITY,
    }
    for name in _FROM_ISOLATION:
        if name in os.environ:
            child[name] = os.environ[name]
    child.update(_fake_states())
    if env:
        child.update(env)
    return child


def _stop(process):
    """超时后停掉子进程和它起的一整组进程，免得孙进程攥着管道让等待卡住。"""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        process.kill()
    process.communicate()


def run(argv, *, cwd, env=None, stdin=None, timeout=None, path_first=()):
    """起一个子进程，等它结束。超时判测试失败（抛 AssertionError）。"""
    argv = [os.fspath(part) for part in argv]
    child_env = _child_env(env, path_first)
    limit = clock.COMMAND_TIMEOUT if timeout is None else timeout
    process = subprocess.Popen(
        argv,
        cwd=cwd,
        env=child_env,
        stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=True,
    )
    try:
        out, err = process.communicate(stdin, timeout=limit)
    except subprocess.TimeoutExpired:
        _stop(process)
        raise AssertionError(f"{Path(argv[0]).name} 超过 {limit} 秒没结束") from None
    except BaseException:
        _stop(process)
        raise
    return Done(process.returncode, out, err)


def install_fake(name, script, state_env, state):
    """把一个假程序装到以后每次 `run` 的 `PATH` 上，返回装它的目录。

    装出来的 `name` 用当前的 Python 跑 `script`，参数原样转过去；`state_env` 等于 `state` 带进子进程。
    """
    if any(word in state_env.upper() for word in _SECRET_WORDS):
        raise ValueError(f"假程序的状态变量名不能带 {'、'.join(_SECRET_WORDS)}：{state_env}")
    if not name or os.sep in name or name in (".", ".."):
        raise ValueError(f"假程序的名字要是一个文件名：{name!r}")
    # 必须在系统临时目录下：测试守卫只放过解析到临时目录里的 herdr、gh。
    directory = Path(tempfile.mkdtemp(prefix=f"orcboard-fake-{name}-"))
    program = directory / name
    python = os.path.abspath(sys.executable)
    target = os.path.abspath(os.fspath(script))
    program.write_text(
        f"#!/bin/sh\nexec {shlex.quote(python)} -I {shlex.quote(target)} \"$@\"\n", encoding="utf-8"
    )
    program.chmod(0o755)
    _fakes.append(_Fake(directory, state_env, str(state)))
    return directory


def clear_fakes():
    """清掉全部已装的假程序。测试在 setUp 里写 `self.addCleanup(clear_fakes)`。"""
    while _fakes:
        shutil.rmtree(_fakes.pop().directory, ignore_errors=True)


def lead(script, *args, **kw):
    """跑 `skills/lead/scripts/<script>`。"""
    return run([sys.executable, CHECKOUT / "skills/lead/scripts" / script, *args], **kw)


def orcboard(*args, **kw):
    """跑检出里的 `orcboard`。"""
    return run([sys.executable, CHECKOUT / "orcboard", *args], **kw)
