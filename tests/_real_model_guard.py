"""Fail tests that try to start a real model process or a real external command."""

import functools
import os
import shlex
import shutil
import subprocess
import tempfile
import unittest.mock
from pathlib import Path

try:
    from . import _isolation
except ImportError:
    import _isolation


MODEL_COMMANDS = frozenset({"claude", "codex", "agy", "gemini"})
EXTERNAL_COMMANDS = frozenset({"herdr", "hc", "gh", "security", "open", "osascript", "tailscale",
                               "kill", "curl", "ssh", "launchctl"})
# Commands that start the command written after them (#1866): the guard reads past them to the real command.
SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_SHELL_OPTIONS_WITH_ARGUMENT = frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"})
_ENV_OPTIONS_WITH_ARGUMENT = frozenset({"-u", "-C", "-P", "--unset", "--chdir"})
_TIMEOUT_OPTIONS_WITH_ARGUMENT = frozenset({"-s", "-k", "--signal", "--kill-after"})
# Words a shell command line may start with before the command itself.
_SHELL_KEYWORDS = frozenset({"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "!", "{", "}",
                             "time", "exec"})
_MAX_DEPTH = 8

_REPO_ROOT = Path(__file__).resolve().parent.parent
_FAKE_BIN = (_REPO_ROOT / "tools" / "fake-bin").resolve()
_GH_COUNT_WRAPPER = (_REPO_ROOT / "tools" / "gh-count" / "gh").resolve()

_REAL_RUN = subprocess.run
_REAL_POPEN = subprocess.Popen


class _ProcessGuard:
    def __init__(self, original):
        self.original = original
        self._orcboard_process_guard = True

    def __call__(self, *args, **kwargs):
        _check_command(args, kwargs)
        return self.original(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self.original, name)


def _check_command(args, kwargs):
    _, detail = _command(args, kwargs)
    for argv, in_script in _real_commands(_argv(args, kwargs)):
        executable = _name(argv[0])
        if executable in MODEL_COMMANDS:
            raise _isolation.guard_hit(f"测试调用了真实模型：{detail}")
        if executable in EXTERNAL_COMMANDS or _is_gh_count_wrapper(argv[0], kwargs):
            if _is_gh_count_wrapper(argv[0], kwargs):
                if _gh_count_finds_a_fake(kwargs):
                    continue
            elif _is_test_fake(executable, kwargs, argv[0] if os.sep in argv[0] else None):
                continue
            elif in_script and os.sep not in argv[0] and not shutil.which(argv[0], path=_search_path(kwargs)):
                continue  # the shell finds no such command on the PATH it gets: nothing real can start
            raise _isolation.guard_hit(f"测试调用了真实命令：{detail}")


def _argv(args, kwargs):
    """The command as a word list; a string command is read as a shell command line."""
    command = args[0] if args else kwargs.get("args")
    if isinstance(command, (list, tuple)):
        return [os.fsdecode(part) if isinstance(part, (bytes, os.PathLike)) else str(part) for part in command]
    if isinstance(command, (str, bytes, os.PathLike)):
        if not isinstance(command, str):
            command = os.fsdecode(os.fspath(command))
        return ["sh", "-c", command]
    return []


def _name(word):
    name = word.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def _real_commands(argv, depth=0, in_script=False):
    """Every command `argv` starts, as (words, in_script): itself, or what `sh -c`, `env`, `timeout` and `nohup`
    run (#1866). `in_script` is true for a command a `sh -c` command line starts."""
    if not argv or depth > _MAX_DEPTH:
        return
    name = _name(argv[0])
    if name in SHELLS:
        script = _shell_script(argv)
        if script is None:
            yield argv, in_script
            return
        for words in _script_commands(script):
            yield from _real_commands(words, depth + 1, True)
    elif name == "env":
        yield from _real_commands(_after_env(argv), depth + 1, in_script)
    elif name == "timeout":
        yield from _real_commands(_after_timeout(argv), depth + 1, in_script)
    elif name == "nohup":
        rest = argv[1:]
        if rest[:1] == ["--"]:
            rest = rest[1:]
        yield from _real_commands(rest, depth + 1, in_script)
    else:
        yield argv, in_script


def _shell_script(argv):
    """The command string of `sh [options] -c <string>`, or None when the shell runs a file or reads stdin."""
    index, has_c = 1, False
    while index < len(argv):
        word = argv[index]
        if word in _SHELL_OPTIONS_WITH_ARGUMENT:
            index += 2
        elif word == "--":
            index += 1
            break
        elif word.startswith("--"):
            index += 1
        elif len(word) > 1 and word[0] in "-+":
            if word[0] == "-" and "c" in word[1:]:
                has_c = True
            index += 1
        else:
            break
    if has_c and index < len(argv):
        return argv[index]
    return None


def _script_commands(script):
    """The word list of each simple command in a shell command line, leading assignments and keywords dropped."""
    lexer = shlex.shlex(script.replace("\n", " ; "), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    try:
        tokens = list(lexer)
    except ValueError:
        tokens = script.split()
    words = []
    for token in tokens + [";"]:
        if token and all(char in "();<>|&" for char in token):
            if words:
                yield words
            words = []
            continue
        if not words and (token in _SHELL_KEYWORDS or _is_assignment(token)):
            continue
        words.append(token)


def _is_assignment(word):
    name, sep, _ = word.partition("=")
    return bool(sep) and name.replace("_", "a").isalnum() and not name[0].isdigit()


def _after_env(argv):
    index = 1
    while index < len(argv):
        word = argv[index]
        if word == "--":
            return argv[index + 1:]
        if word in ("-S", "--split-string") and index + 1 < len(argv):
            return ["sh", "-c", " ".join(argv[index + 1:])]
        if word in _ENV_OPTIONS_WITH_ARGUMENT:
            index += 2
        elif word.startswith("-") or _is_assignment(word):
            index += 1
        else:
            return argv[index:]
    return []


def _after_timeout(argv):
    index = 1
    while index < len(argv):
        word = argv[index]
        if word == "--":
            index += 1
            break
        if word in _TIMEOUT_OPTIONS_WITH_ARGUMENT:
            index += 2
        elif word.startswith("-") and len(word) > 1 and not word[1:2].isdigit():
            index += 1
        else:
            break
    return argv[index + 1:]  # the word at `index` is the duration


def _command(args, kwargs):
    if args:
        command = args[0]
    else:
        command = kwargs.get("args")
    if isinstance(command, (list, tuple)):
        if not command:
            return None, ""
        parts = [os.fsdecode(part) if isinstance(part, (bytes, os.PathLike)) else str(part)
                 for part in command]
        detail = shlex.join(parts)
    else:
        if not isinstance(command, (str, bytes, os.PathLike)):
            return None, ""
        if not isinstance(command, str):
            command = os.fsdecode(os.fspath(command))
        detail = command.strip()
        try:
            parts = shlex.split(command)
        except ValueError:
            parts = command.split()
    if not parts:
        return None, detail
    return _name(parts[0]), detail


def _search_path(kwargs):
    env = kwargs.get("env")
    return env.get("PATH", "") if isinstance(env, dict) else os.environ.get("PATH", "")


def _is_gh_count_wrapper(word, kwargs):
    if _name(word) != "gh":
        return False
    resolved = word if os.sep in word else shutil.which(word, path=_search_path(kwargs))
    return bool(resolved) and os.path.realpath(resolved) == str(_GH_COUNT_WRAPPER)


def _gh_count_finds_a_fake(kwargs):
    """tools/gh-count/gh drops its own directory from PATH and runs the first gh left (#1866). Let it through only
    when that gh is a fake: tools/fake-bin's, or a test's stub under the temporary directory."""
    own_dir = str(_GH_COUNT_WRAPPER.parent)
    path = os.pathsep.join(part for part in _search_path(kwargs).split(os.pathsep) if part != own_dir)
    found = shutil.which("gh", path=path)
    if not found or os.path.realpath(found) == str(_GH_COUNT_WRAPPER):
        return True  # the wrapper stops by itself: no gh to run
    found = os.path.realpath(found)
    return found.startswith(str(_FAKE_BIN) + os.sep) or _under_temp(found)


# The temporary directory when the guard was installed. A test may point tempfile.tempdir at a directory of its own
# and keep its stubs next to it (tests/test_resources_gh_count.py); those stay under this one.
_TEMP_ROOT_AT_INSTALL = os.path.realpath(tempfile.gettempdir())


def _under_temp(path):
    """True when `path` is under the temporary directory, as it is now or as it was when the guard was installed."""
    resolved = os.path.realpath(path)
    roots = {_TEMP_ROOT_AT_INSTALL, os.path.realpath(tempfile.gettempdir())}
    return any(resolved.startswith(root + os.sep) for root in roots)


def _first_part(args, kwargs):
    command = args[0] if args else kwargs.get("args")
    if isinstance(command, (list, tuple)) and command:
        return os.fsdecode(os.fspath(command[0]))
    return None


def _is_test_fake(executable, kwargs, executable_path=None):
    """True when PATH resolves the command to a file under the system temp directory.

    A test puts its own fake herdr/gh first on PATH inside a temporary directory
    (tests/lead). That fake is allowed; the real binaries, which live outside the
    temp directory, stay blocked.
    """
    env = kwargs.get("env")
    path = env.get("PATH", "") if isinstance(env, dict) else os.environ.get("PATH", "")
    if executable_path is not None and os.sep in executable_path:
        resolved = executable_path
    else:
        resolved = shutil.which(executable, path=path)
    if not resolved:
        return False
    return _under_temp(resolved)


def _is_real_process_runner(runner, original):
    if runner is original:
        return True
    return isinstance(runner, _ProcessGuard) and runner.original is original


def install():
    if not isinstance(subprocess.Popen, _ProcessGuard):
        subprocess.Popen = _ProcessGuard(subprocess.Popen)

    import infer

    call_model = infer.call_model
    if not getattr(call_model, "_orcboard_guarded", False):
        @functools.wraps(call_model)
        def guarded_call_model(*args, **kwargs):
            run = infer.subprocess.run
            popen = infer.subprocess.Popen
            if (
                _is_real_process_runner(run, _REAL_RUN)
                and _is_real_process_runner(popen, _REAL_POPEN)
                and not isinstance(run, unittest.mock.Mock)
                and not isinstance(popen, unittest.mock.Mock)
            ):
                raise _isolation.guard_hit("测试调用了真实模型：infer.call_model")
            return call_model(*args, **kwargs)

        guarded_call_model._orcboard_guarded = True
        infer.call_model = guarded_call_model
