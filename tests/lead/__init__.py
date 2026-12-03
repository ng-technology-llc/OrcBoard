"""领队技能的快测试（issue #1357）。"""

import atexit
import os
import shutil
import tempfile
import unittest
import unittest.case
import unittest.suite
from pathlib import Path

# 这些测试会在临时仓库里直接 `git commit`。CI 机器上没有 git 身份，提交会以 128 退出
# （日志：Author identity unknown）；本机能从主机名推出身份，所以只在 CI 上才红。
# 不能用 GIT_AUTHOR_* 环境变量：`tests/_isolation.py` 和 `tests/test_test_isolation.py` 规定
# 环境里不得有名字带 AUTH／KEY／TOKEN 的变量，设了也会被清掉。
# 改成一份只含占位身份（不是真实邮箱）的 gitconfig，经 GIT_CONFIG_GLOBAL 指过去（连「全局配置设成 /dev/null」的环境也盖掉）。
_identity_dir = Path(tempfile.mkdtemp(prefix="lead-test-gitconfig-"))
atexit.register(shutil.rmtree, _identity_dir, ignore_errors=True)
_identity_file = _identity_dir / "gitconfig"
_identity_file.write_text("[user]\n\tname = lead-test\n\temail = lead-test@example.invalid\n", encoding="utf-8")
os.environ["GIT_CONFIG_GLOBAL"] = str(_identity_file)


# 整组（快的和三个真 git 的慢模块，#1358）由 CI 的 lead-slow 任务跑（#1472）。
# test 任务设 LEAD_GROUP_SKIP=1，这时包的发现整组不收；其余情况（本机整套检查、lead-slow 任务）照常全收。
def load_tests(loader, standard_tests, pattern):
    """unittest 的 load_tests 协议：包的发现由这里接管，子模块要自己发现（见 unittest 文档）。"""
    if os.environ.get("LEAD_GROUP_SKIP") == "1":
        return unittest.TestSuite()
    here = os.path.dirname(os.path.abspath(__file__))
    repo_root = os.path.dirname(os.path.dirname(here))
    return loader.discover(start_dir=here, pattern=pattern or "test*.py", top_level_dir=repo_root)


# 被测检出的协作目录不许写（#2136）。检出里没有 .claude/coord 时（worktree 和 CI 的检出都没有），roles.py 把
# decisions.md、dispatch-<n>.json 写进 <检出>/.scratch/coord（coordinator_directory()）。领队测试调脚本时没传
# --coord-dir、也没在临时目录里跑，就写进了被测检出；合入后清理看到这个不在可重建清单里的被忽略目录，判
# ignored-files，实现和评审目录都收不掉。
# 守卫只看本包（tests.lead.*）的用例：每条用例从 setUp 开始到测试方法结束，这个目录里多了、少了或改了文件，就在
# 测试方法里判失败，所以带 expectedFailure 的用例照常算预期失败；setUpClass、tearDown、tearDownClass 里写的，在类
# 结束时记一条错误。检出里原先留下的文件不算，只比前后。
CHECKOUT_COORD = Path(__file__).resolve().parents[2] / ".scratch" / "coord"
_COORD_SCOPE = __name__ + "."
_COORD_FIX = "改法：调脚本时传 --coord-dir <临时目录>，或者在临时目录里跑（#2136）"


def _coord_files():
    """被测检出协作目录里的每个文件（相对路径）及其大小、修改时间；目录不在时为空。"""
    directory = CHECKOUT_COORD
    found = {}
    if not directory.is_dir():
        return found
    for parent, _dirs, names in os.walk(directory):
        for name in names:
            path = Path(parent) / name
            try:
                status = path.stat()
            except OSError:
                continue
            found[path.relative_to(directory).as_posix()] = (status.st_size, status.st_mtime_ns)
    return found


def _coord_changes(before, after):
    changes = []
    for name in sorted(set(before) | set(after)):
        if name not in before:
            changes.append(f"{name}（新加了）")
        elif name not in after:
            changes.append(f"{name}（删掉了）")
        elif before[name] != after[name]:
            changes.append(f"{name}（改了）")
    return changes


def _coord_message(where, changes):
    return f"{where} 往被测检出的 {CHECKOUT_COORD} 里写了：{'、'.join(changes)}\n{_COORD_FIX}"


def _in_coord_scope(cls):
    return isinstance(cls, type) and cls.__module__.startswith(_COORD_SCOPE)


class _ClassWindow:
    """当前这个类的守卫记账：最近一次快照，和不在任何用例窗口里出现的改动。"""

    last = None
    stray = []


def _install_coord_check():
    case = unittest.case.TestCase
    suite = unittest.suite.TestSuite
    if getattr(case._callTestMethod, "_orcboard_coord_check", False):
        return
    original_set_up = case._callSetUp
    original_method = case._callTestMethod
    original_class_set_up = suite._handleClassSetUp
    original_class_tear_down = suite._tearDownPreviousClass

    def _callSetUp(self):
        if _in_coord_scope(type(self)):
            now = _coord_files()
            if _ClassWindow.last is not None:
                _ClassWindow.stray = _ClassWindow.stray + _coord_changes(_ClassWindow.last, now)
            self._orcboard_coord_before = now
        return original_set_up(self)

    def _callTestMethod(self, method):
        before = self.__dict__.pop("_orcboard_coord_before", None)
        if before is None:
            return original_method(self, method)
        try:
            outcome = original_method(self, method)
        finally:
            after = _coord_files()
            _ClassWindow.last = after
        changes = _coord_changes(before, after)
        if changes:
            raise AssertionError(_coord_message(self.id(), changes))
        return outcome

    def _handleClassSetUp(self, test, result):
        current = test.__class__
        if getattr(result, "_previousTestClass", None) is not current and _in_coord_scope(current):
            _ClassWindow.last, _ClassWindow.stray = _coord_files(), []
        return original_class_set_up(self, test, result)

    def _tearDownPreviousClass(self, test, result):
        previous = getattr(result, "_previousTestClass", None)
        outcome = original_class_tear_down(self, test, result)
        if previous is None or previous is test.__class__ or not _in_coord_scope(previous):
            return outcome
        if _ClassWindow.last is None:
            return outcome
        stray = _ClassWindow.stray + _coord_changes(_ClassWindow.last, _coord_files())
        _ClassWindow.last, _ClassWindow.stray = None, []
        if stray:
            name = f"{previous.__module__}.{previous.__qualname__}"
            holder = unittest.suite._ErrorHolder(f"coord dir check ({name})")
            error = AssertionError(_coord_message(f"{name} 的 setUpClass、tearDown 或 tearDownClass", stray))
            result.addError(holder, (AssertionError, error, None))
        return outcome

    _callTestMethod._orcboard_coord_check = True
    case._callSetUp = _callSetUp
    case._callTestMethod = _callTestMethod
    suite._handleClassSetUp = _handleClassSetUp
    suite._tearDownPreviousClass = _tearDownPreviousClass


_install_coord_check()
