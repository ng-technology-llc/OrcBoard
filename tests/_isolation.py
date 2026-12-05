"""Keep test processes away from the running board's state and caches."""

import atexit
import os
import shutil
import sys
import tempfile
import unittest.case
from pathlib import Path


class GuardHit(AssertionError):
    """A test guard stopped a call. Not an OSError, so product code's `except OSError` does not hide it."""


# Every guard hit of this process (#1866). Product code often wraps the call a guard stops in `except Exception`,
# which swallows the error and leaves the test green; the exit check below therefore fails the whole run (exit 3)
# for every hit still here. A hit a test expected, caught by assertRaises / assertRaisesRegex, is taken back out.
_guard_hits = []


def guard_hit(message):
    """Record a guard hit and return the error the guard raises."""
    error = GuardHit(message)
    error.test_id = _running_test()
    _guard_hits.append(error)
    return error


def _running_test():
    """The test the hit happened in; for a hit in a thread a test started, the frames it came through instead."""
    frame = sys._getframe(1)
    repo = str(Path(__file__).resolve().parent.parent) + os.sep
    seen = []
    while frame is not None:
        candidate = frame.f_locals.get("self")
        if isinstance(candidate, unittest.case.TestCase):
            return candidate.id()
        name = frame.f_code.co_filename
        if name.startswith(repo) and not os.path.basename(name).startswith("_"):
            seen.append(f"{name[len(repo):]}:{frame.f_lineno}")
        frame = frame.f_back
    return " ← ".join(seen[:6]) or None


def _take_back_expected_hit(error):
    for index, hit in enumerate(_guard_hits):
        if hit is error:
            del _guard_hits[index]
            return


def _install_expected_hits():
    context = unittest.case._AssertRaisesContext
    if getattr(context.__exit__, "_orcboard_expected_hits", False):
        return
    original_exit = context.__exit__

    def __exit__(self, exc_type, exc_value, tb):
        handled = original_exit(self, exc_type, exc_value, tb)
        if handled and isinstance(exc_value, GuardHit):
            _take_back_expected_hit(exc_value)
        return handled

    __exit__._orcboard_expected_hits = True
    context.__exit__ = __exit__


# Shared state every test class has to put back (#1905): `web.handler.Handler`'s class attributes and os.environ.
# A snapshot is taken when a class starts (after setUpModule) and compared when it ends (after tearDownClass and the
# class cleanups); any attribute or variable added, removed or changed fails the run with one line naming it and the
# class. patch.object / patch.dict with addCleanup (or a with block) put it back.
_MISSING = object()


def _handler_class():
    try:
        import web.handler
    except Exception:  # a run without the board's code on the path (or one that cannot import it) has no Handler
        return None
    return web.handler.Handler


def _shared_state():
    handler = _handler_class()
    return {
        "handler": (handler, dict(vars(handler)) if handler is not None else {}),
        "environ": dict(os.environ),
    }


def _same(before, after):
    if before is after:
        return True
    try:
        return bool(before == after)
    except Exception:
        return False


def _changed(before, after):
    """The names whose value differs between two snapshots: added, removed or replaced."""
    names = []
    for name in sorted(set(before) | set(after)):
        old, new = before.get(name, _MISSING), after.get(name, _MISSING)
        if old is _MISSING:
            names.append((name, "新加了"))
        elif new is _MISSING:
            names.append((name, "删掉了"))
        elif not _same(old, new):
            names.append((name, "改了"))
    return names


def _shared_state_left_changed(cls, snapshot):
    where = f"{cls.__module__}.{cls.__qualname__}"
    lines = []
    handler, attributes = snapshot["handler"]
    if handler is not None:
        for name, how in _changed(attributes, dict(vars(handler))):
            lines.append(f"{where} 结束时 {how} web.handler.Handler.{name} 没还原")
    for name, how in _changed(snapshot["environ"], dict(os.environ)):
        lines.append(f"{where} 结束时 {how} os.environ[{name!r}] 没还原")
    return lines


def _install_restore_check():
    import unittest.suite

    suite = unittest.suite.TestSuite
    if getattr(suite._handleClassSetUp, "_orcboard_restore_check", False):
        return
    original_set_up = suite._handleClassSetUp
    original_tear_down = suite._tearDownPreviousClass

    def _handleClassSetUp(self, test, result):
        current = test.__class__
        if getattr(result, "_previousTestClass", None) is not current:
            result._orcboard_shared_state = (current, _shared_state())
        return original_set_up(self, test, result)

    def _tearDownPreviousClass(self, test, result):
        previous = getattr(result, "_previousTestClass", None)
        outcome = original_tear_down(self, test, result)
        if previous is None or previous is test.__class__:
            return outcome
        taken = getattr(result, "_orcboard_shared_state", None)
        if not taken or taken[0] is not previous:
            return outcome
        result._orcboard_shared_state = None
        lines = _shared_state_left_changed(previous, taken[1])
        if lines:
            message = "\n".join(lines) + "\n改法：mock.patch.object / mock.patch.dict 加 addCleanup（#1905）"
            holder = unittest.suite._ErrorHolder(f"shared state check ({previous.__module__}.{previous.__qualname__})")
            result.addError(holder, (AssertionError, AssertionError(message), None))
        return outcome

    _handleClassSetUp._orcboard_restore_check = True
    suite._handleClassSetUp = _handleClassSetUp
    suite._tearDownPreviousClass = _tearDownPreviousClass


def _check_fake_bin_log():
    if _guard_hits:
        sys.stderr.write("测试撞上了守卫（被 except 吞掉也判失败）：\n")
        for hit in _guard_hits:
            where = f"（{hit.test_id}）" if hit.test_id else ""
            sys.stderr.write(f"  {hit}{where}\n")
        sys.stderr.flush()
        os._exit(3)
    log_path = os.environ.get("ORCBOARD_FAKE_BIN_LOG")
    if not log_path or not os.path.isfile(log_path):
        return
    try:
        with open(log_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
    except OSError:
        return
    if content.strip():
        sys.stderr.write(content)
        if not content.endswith("\n"):
            sys.stderr.write("\n")
        sys.stderr.flush()
        os._exit(3)
    else:
        try:
            os.remove(log_path)
        except OSError:
            pass


def isolate_runtime():
    for key in list(os.environ):
        if key.startswith("HERDR_") or key.startswith("HC_"):
            os.environ.pop(key, None)
        elif key == "ORCBOARD_DIRECT_KEY":
            os.environ.pop(key, None)
        elif any(word in key.upper() for word in ("KEY", "TOKEN", "SECRET", "PASSWORD", "AUTH")):
            os.environ.pop(key, None)

    os.environ["ORCBOARD_NO_RAISE"] = "1"

    try:
        from . import _real_state_guard
    except (ImportError, ValueError):
        import _real_state_guard
    _real_state_guard.install()

    repo_root = Path(__file__).resolve().parent.parent
    fake_bin = str((repo_root / "tools" / "fake-bin").resolve())
    current_path = os.environ.get("PATH", "")
    path_parts = current_path.split(os.pathsep) if current_path else []
    if not path_parts or path_parts[0] != fake_bin:
        os.environ["PATH"] = f"{fake_bin}{os.pathsep}{current_path}" if current_path else fake_bin

    if not os.environ.get("ORCBOARD_FAKE_BIN_LOG"):
        fd, log_path = tempfile.mkstemp(prefix="orcboard-fake-bin-", suffix=".log")
        os.close(fd)
        os.environ["ORCBOARD_FAKE_BIN_LOG"] = log_path

    if not getattr(_check_fake_bin_log, "_registered", False):
        atexit.register(_check_fake_bin_log)
        _check_fake_bin_log._registered = True
    _install_expected_hits()
    _install_restore_check()

    # A test home kept in the environment (tools/check.sh, a child run) still decides HOME and the state path: a
    # shell that kept only ORCBOARD_TEST_HOME would otherwise leave the real ones in place (#1866).
    if os.environ.get("ORCBOARD_TEST_HOME"):
        root = Path(os.environ["ORCBOARD_TEST_HOME"])
    else:
        root = Path(tempfile.mkdtemp(prefix="orcboard-tests-")).resolve()
        atexit.register(shutil.rmtree, root, ignore_errors=True)
        os.environ["ORCBOARD_TEST_HOME"] = str(root)
    os.environ["HOME"] = str(root)
    os.environ["ORCBOARD_STATE"] = str(root / ".local" / "state" / "orcboard" / "state.json")


isolate_runtime()
