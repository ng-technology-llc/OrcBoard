"""一份数据目录同时只许一个可写的看板进程（#71）。

锁在 `store/instance_lock.py`，启动时由 `web.app._claim_state_dir()` 去拿；最后一组用例真起 `server.py`，
守住「普通启动不被挡、第二个被挡、被杀后能再起」。
"""

import contextlib
import importlib
import io
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
REC_BIN = REPO_ROOT / "tools" / "rec-bin"
LIVE_PORT = 7788

# 一个肯定没有进程用着的进程号：大过 Linux（4194304）和 macOS（99998）的进程号上限。
DEAD_PID = 2147483000

# 照 tools/idle_budget.py 的 _DROP_ENV：继承来的这几个变量会让副本变成只读、去跑真命令或换监听地址。
DROP_ENV = (
    "ORCBOARD_READONLY",
    "ORCBOARD_REC_REAL_PATH",
    "ORCBOARD_ALLOWED_HOSTS",
    "ORCBOARD_PROFILE_SECONDS",
)

BUSY_WORDS = "已经有一个看板进程在用"


def lock_module(test):
    """`store.instance_lock`；还没有这个模块时让用例按「缺少目标行为」失败，而不是收不起来。"""
    try:
        return importlib.import_module("store.instance_lock")
    except ModuleNotFoundError as exc:
        if exc.name != "store.instance_lock":
            raise
        test.fail("还没有 store/instance_lock.py：看板启动时不拿数据目录的锁")


def claim_state_dir(test):
    """`web.app._claim_state_dir`；还没有时按「缺少目标行为」失败。"""
    import web.app

    claim = getattr(web.app, "_claim_state_dir", None)
    if claim is None:
        test.fail("web.app 还没有 _claim_state_dir()：main() 启动时不拿数据目录的锁")
    return claim


def release_if_present():
    """测试之间不留锁：模块在就调它的 release()。"""
    module = sys.modules.get("store.instance_lock")
    if module is not None and hasattr(module, "release"):
        module.release()


class AcquireTest(unittest.TestCase):
    def setUp(self):
        self.lock = lock_module(self)
        self.addCleanup(release_if_present)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "state"

    def test_second_acquire_in_same_process_is_busy_until_release(self):
        self.lock.acquire(self.directory)
        self.assertTrue((self.directory / "server.lock").is_file())

        with self.assertRaises(self.lock.Busy) as caught:
            self.lock.acquire(self.directory)
        self.assertEqual(caught.exception.holder_pid, os.getpid())
        self.assertEqual(Path(caught.exception.directory), self.directory)

        self.lock.release()
        fd = self.lock.acquire(self.directory)
        self.assertIsInstance(fd, int)

    def test_leftover_lock_file_from_a_killed_process_does_not_block(self):
        # 进程被杀后锁文件还在，里面是它的进程号，但没有谁拿着锁。
        self.directory.mkdir(parents=True)
        lock_file = self.directory / "server.lock"
        lock_file.write_text(f"{DEAD_PID}\n", encoding="utf-8")

        self.lock.acquire(self.directory)

        self.assertEqual(lock_file.read_text(encoding="utf-8"), f"{os.getpid()}\n")

    def test_lock_fd_is_not_inherited_by_child_processes(self):
        fd = self.lock.acquire(self.directory)
        self.assertFalse(os.get_inheritable(fd))


class RefusalLinesTest(unittest.TestCase):
    def setUp(self):
        self.lock = lock_module(self)
        self.addCleanup(release_if_present)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / "state"

    def busy(self):
        with self.assertRaises(self.lock.Busy) as caught:
            self.lock.acquire(self.directory)
        return caught.exception

    def test_lines_name_the_holder_and_the_readonly_copy(self):
        self.lock.acquire(self.directory)
        busy = self.busy()

        lines = self.lock.refusal_lines(busy)

        self.assertEqual(len(lines), 2, lines)
        self.assertIn(BUSY_WORDS, lines[0])
        self.assertIn(str(self.directory), lines[0])
        self.assertIn(f"pid {os.getpid()}", lines[0])
        self.assertIn("docs/readonly.md", lines[1])

    def test_unreadable_holder_pid_is_written_as_unknown(self):
        self.lock.acquire(self.directory)
        # 拿着锁的进程号读不出来：锁文件被清空了。
        (self.directory / "server.lock").write_text("", encoding="utf-8")
        busy = self.busy()
        self.assertIsNone(busy.holder_pid)

        lines = self.lock.refusal_lines(busy)

        self.assertEqual(len(lines), 2, lines)
        self.assertIn(BUSY_WORDS, lines[0])
        self.assertIn("pid 未知", lines[0])
        self.assertIn("docs/readonly.md", lines[1])


class ClaimStateDirTest(unittest.TestCase):
    def setUp(self):
        import readonly
        import store.state

        self.readonly = readonly
        self.state = store.state
        self.claim = claim_state_dir(self)
        self.addCleanup(release_if_present)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_readonly_instance_creates_no_lock_file(self):
        state_dir = self.root / "state"
        state_dir.mkdir()
        (state_dir / "state.json").write_text('{"projects": {}}\n', encoding="utf-8")
        with mock.patch.object(self.readonly, "ENABLED", True), \
                mock.patch.object(self.state, "STATE_PATH", state_dir / "state.json"):
            self.claim()
        self.assertFalse((state_dir / "server.lock").exists())
        self.assertEqual(sorted(p.name for p in state_dir.iterdir()), ["state.json"])

    def test_unwritable_state_dir_warns_and_lets_the_board_start(self):
        # 数据目录的位置上是一个普通文件：目录建不出来，锁也拿不到，但这不是「另一个进程在用」。
        blocker = self.root / "state"
        blocker.write_text("不是目录\n", encoding="utf-8")
        err = io.StringIO()
        with mock.patch.object(self.readonly, "ENABLED", False), \
                mock.patch.object(self.state, "STATE_PATH", blocker / "state.json"), \
                contextlib.redirect_stderr(err):
            try:
                self.claim()
            except SystemExit as exc:
                self.fail(f"数据目录不能写时不该挡住启动，却退出了（{exc.code}）")
        self.assertTrue(err.getvalue().strip(), "数据目录不能写时应在标准错误留一行说明")
        self.assertTrue(blocker.is_file())


def free_port():
    for _ in range(30):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        if port != LIVE_PORT:
            return port
    raise RuntimeError("取不到空闲端口")


def health_ok(port):
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=1) as response:
            return response.status == 200
    except OSError:
        return False


def signal_group(group):
    try:
        os.killpg(group, signal.SIGKILL)
    except ProcessLookupError:
        pass  # 组里已经没有进程


def live_group_members(group):
    """组里还活着的进程，每个一行「进程号 命令行」；僵尸已经不会写文件，不算。"""
    try:
        os.killpg(group, 0)
    except ProcessLookupError:
        return []
    listing = subprocess.run(["ps", "-A", "-o", "pid=,pgid=,stat=,args="], capture_output=True, text=True,
                             timeout=10, check=True).stdout
    left = []
    for line in listing.splitlines():
        fields = line.split(None, 3)
        if len(fields) >= 3 and fields[1] == str(group) and not fields[2].startswith("Z"):
            left.append(f"{fields[0]} {fields[3] if len(fields) > 3 else ''}".rstrip())
    return left


class RealServerLockTest(unittest.TestCase):
    """真起 server.py：A 起得来；同一份数据的 B 退出码 3；SIGKILL 掉 A 后锁文件还在，C 照样起得来。"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)  # 最先登记、最后执行：进程都停了再删目录
        self.work = Path(tmp.name)
        (self.work / "home").mkdir()
        self.state_path = self.work / "state" / "state.json"

    def env(self, port):
        # 隔离照 ui/scripts/fixture-instance.sh 起 server.py 的那段，再按 tools/idle_budget.py 补齐。
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in DROP_ENV and not k.startswith(("HERDR_", "HC_"))
        }
        caller_path = env.get("PATH", "")
        env["PATH"] = f"{REC_BIN}{os.pathsep}{caller_path}" if caller_path else str(REC_BIN)
        env["HOME"] = str(self.work / "home")
        env["ORCBOARD_PORT"] = str(port)
        env["ORCBOARD_STATE"] = str(self.state_path)
        env["ORCBOARD_REMOTE_CONFIG"] = str(self.work / "remote.json")
        env["ORCBOARD_UI_DIR"] = str(self.work / "ui")
        env["ORCBOARD_UI_DEPS_DIR"] = str(self.work / "ui-deps")
        env["ORCBOARD_REC_LOG"] = str(self.work / "rec.log")
        env["ORCBOARD_CSWAP"] = ""
        env["ORCBOARD_AGY_SWAP"] = ""
        # 看板起的、不在 tools/rec-bin 里的命令落到 tools/fake-bin：记进这份副本自己的日志，不记进测试进程的。
        env["ORCBOARD_FAKE_BIN_LOG"] = str(self.work / "fake-bin.log")
        return env

    def start(self, name, port):
        out = (self.work / f"{name}.out").open("w", encoding="utf-8")
        err = (self.work / f"{name}.err").open("w", encoding="utf-8")
        self.addCleanup(out.close)
        self.addCleanup(err.close)
        # 自成一个进程组（组号 = 它的进程号）：收尾连它起的子进程一起停，不只停它自己。
        proc = subprocess.Popen([sys.executable, str(REPO_ROOT / "server.py")], cwd=REPO_ROOT, env=self.env(port),
                                stdin=subprocess.DEVNULL, stdout=out, stderr=err, start_new_session=True)
        self.addCleanup(self.stop, proc)
        return proc

    def stop(self, proc):
        # 只杀 server.py 时，它起的 tools/rec-bin/_rec 还活着，删临时目录的同时又往最上层的 rec.log 追加，
        # 最后一步 rmdir 就报「目录非空」。所以对整个组发 SIGKILL，等组里没有活着的进程再往下走。
        group = proc.pid
        signal_group(group)
        proc.wait(timeout=10)
        deadline = time.monotonic() + 10
        while True:
            left = live_group_members(group)
            if not left:
                return
            if time.monotonic() >= deadline:
                self.fail(f"进程组 {group} 10 秒内没有停干净，还剩：\n" + "\n".join(left))
            signal_group(group)
            time.sleep(0.02)

    def stderr_of(self, name):
        return (self.work / f"{name}.err").read_text(encoding="utf-8", errors="replace")

    def wait_healthy(self, name, proc, port, seconds):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if health_ok(port):
                return
            if proc.poll() is not None:
                self.fail(f"{name} 没起来就退出了（退出码 {proc.returncode}）：{self.stderr_of(name)[-600:]}")
            time.sleep(0.05)
        self.fail(f"{name} {seconds} 秒内没有在 /api/health 应答：{self.stderr_of(name)[-600:]}")

    def test_second_writer_on_same_data_is_refused_and_a_killed_holder_does_not_block(self):
        port_a = free_port()
        a = self.start("A", port_a)
        self.wait_healthy("A", a, port_a, 30)

        port_b = free_port()
        while port_b == port_a:
            port_b = free_port()
        b = self.start("B", port_b)
        b_answered = False
        deadline = time.monotonic() + 20
        while b.poll() is None and time.monotonic() < deadline:
            b_answered = b_answered or health_ok(port_b)
            time.sleep(0.05)
        b_answered = b_answered or health_ok(port_b)
        self.assertIsNotNone(b.returncode, "同一份数据上的第二个看板进程 20 秒内没有退出")
        self.assertEqual(b.returncode, 3, self.stderr_of("B")[-600:])
        b_err = self.stderr_of("B")
        self.assertIn(BUSY_WORDS, b_err)
        self.assertIn(str(a.pid), b_err)
        self.assertFalse(b_answered, "被拒的第二个进程不该在自己的端口上应答")

        a.send_signal(signal.SIGKILL)
        a.wait(timeout=10)
        self.assertTrue((self.state_path.parent / "server.lock").is_file(), "被杀的进程留下的锁文件应当还在")

        port_c = free_port()
        c = self.start("C", port_c)
        self.wait_healthy("C", c, port_c, 30)


if __name__ == "__main__":
    unittest.main()
