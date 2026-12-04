"""`orcboard stop`、`orcboard autostart on|off` 认检出（#71）：自启配置指向别的检出时不动它，`--adopt` 才动。

载入 `orcboard` 的办法照 tests/test_orcboard_lead_guard.py 的 load_cli；每条用例载入一份新的模块，
只在 systemctl、launchctl、端口探测和等待这些边界上换替身。
"""

import contextlib
import importlib.machinery
import importlib.util
import io
import plistlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
UNIT_NAME = "orcboard.service"


def load_cli():
    """按文件路径载入没有 .py 后缀的 `orcboard`，不往检出里写字节码。"""
    loader = importlib.machinery.SourceFileLoader("orcboard_cli_adopt_under_test", str(REPO_ROOT / "orcboard"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    keep = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = keep
    return module


def unit_for(checkout, state_dir):
    """照 orcboard 的 unit_text 写法，指向 `checkout` 的单元文件。"""
    return "\n".join([
        "[Unit]",
        "Description=OrcBoard",
        "",
        "[Service]",
        f"WorkingDirectory={checkout}",
        f"ExecStart=/usr/bin/python3 {checkout}/server.py",
        f'Environment="HOME={state_dir.parent}"',
        'Environment="PATH=/usr/local/bin:/usr/bin:/bin"',
        "Restart=always",
        "RestartSec=5",
        f"StandardOutput=append:{state_dir}/server.log",
        f"StandardError=append:{state_dir}/server.log",
        "",
        "[Install]",
        "WantedBy=default.target",
    ]) + "\n"


def plist_for(checkout, state_dir):
    """照 orcboard 的 plist_config 写法，指向 `checkout` 的 launchd 配置。"""
    return plistlib.dumps({
        "Label": "orcboard",
        "ProgramArguments": ["/usr/bin/python3", f"{checkout}/server.py"],
        "WorkingDirectory": str(checkout),
        "EnvironmentVariables": {"HOME": str(state_dir.parent), "PATH": "/opt/homebrew/bin:/usr/bin:/bin"},
        "ProcessType": "Interactive",
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 5,
        "StandardOutPath": f"{state_dir}/server.log",
        "StandardErrorPath": f"{state_dir}/server.log",
    })


class AdoptFixture(unittest.TestCase):
    """两份检出 A、B；脚本当作装在 A 里，自启配置按用例指向 A 或 B。"""

    platform = None

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.checkout_a = root / "checkout-a"
        self.checkout_b = root / "checkout-b"
        for checkout in (self.checkout_a, self.checkout_b):
            checkout.mkdir()
            (checkout / "server.py").write_text("# 看板入口（测试用）\n", encoding="utf-8")
        self.state_dir = root / "home" / "state"
        self.state_dir.mkdir(parents=True)

        self.cli = load_cli()
        self.unit = root / "home" / ".config" / "systemd" / "user" / UNIT_NAME
        self.plist = root / "home" / "Library" / "LaunchAgents" / "orcboard.plist"
        self.calls = []
        patches = {
            "PLATFORM": self.platform,
            "HERE": self.checkout_a,
            "SERVER": self.checkout_a / "server.py",
            "STATE": self.state_dir,
            "PID": self.state_dir / "server.pid",
            "LOG": self.state_dir / "server.log",
            "UNIT": self.unit,
            "PLIST": self.plist,
            "systemctl": self.fake_systemctl,
            "launchctl": self.fake_launchctl,
            "responding": lambda: False,
            "wait_up": lambda seconds=10: False,
            "wait_gone": lambda seconds=10: True,
            "linger_hint": lambda: None,
        }
        for name, value in patches.items():
            patcher = mock.patch.object(self.cli, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def fake_systemctl(self, *args):
        self.calls.append(("systemctl", *args))
        if args and args[0] == "show":
            return subprocess.CompletedProcess(["systemctl", "--user", *args], 0, "MainPID=123\nActiveState=active\n", "")
        return subprocess.CompletedProcess(["systemctl", "--user", *args], 0, "", "")

    def fake_launchctl(self, *args):
        self.calls.append(("launchctl", *args))
        if args and args[0] == "print":
            return subprocess.CompletedProcess(["launchctl", *args], 0, "orcboard = {\n\tpid = 123\n}\n", "")
        return subprocess.CompletedProcess(["launchctl", *args], 0, "", "")

    def verbs(self):
        return [call[1] for call in self.calls if len(call) > 1]

    def run_main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = self.cli.main(list(argv))
        return code, out.getvalue()


class LinuxUnitElsewhereTest(AdoptFixture):
    platform = "linux"

    def setUp(self):
        super().setUp()
        self.unit.parent.mkdir(parents=True)
        self.original = unit_for(self.checkout_b, self.state_dir)
        self.unit.write_text(self.original, encoding="utf-8")

    def test_stop_leaves_other_checkouts_service_running(self):
        code, out = self.run_main("stop")
        self.assertEqual(code, 1, out)
        self.assertIn("orcboard stop --adopt", out)
        self.assertNotIn("stop", self.verbs())

    def test_stop_with_adopt_stops_the_service(self):
        code, out = self.run_main("stop", "--adopt")
        self.assertEqual(code, 0, out)
        self.assertIn(("systemctl", "stop", UNIT_NAME), self.calls)

    def test_autostart_off_leaves_other_checkouts_unit_alone(self):
        code, out = self.run_main("autostart", "off")
        self.assertEqual(code, 1, out)
        self.assertIn("orcboard autostart off --adopt", out)
        self.assertTrue(self.unit.exists())
        self.assertEqual(self.unit.read_text(encoding="utf-8"), self.original)
        self.assertNotIn("disable", self.verbs())

    def test_autostart_off_with_adopt_removes_the_unit(self):
        code, out = self.run_main("autostart", "off", "--adopt")
        self.assertEqual(code, 0, out)
        self.assertFalse(self.unit.exists())

    def test_autostart_on_does_not_rewrite_other_checkouts_unit(self):
        code, out = self.run_main("autostart", "on")
        self.assertEqual(code, 1, out)
        self.assertIn("orcboard autostart on --adopt", out)
        self.assertEqual(self.unit.read_text(encoding="utf-8"), self.original)
        self.assertFalse({"enable", "stop", "restart", "disable"} & set(self.verbs()), self.calls)

    def test_restart_without_adopt_is_still_refused(self):
        code, out = self.run_main("restart")
        self.assertEqual(code, 1, out)
        self.assertIn("orcboard restart --adopt", out)
        self.assertEqual(self.unit.read_text(encoding="utf-8"), self.original)


class DarwinPlistElsewhereTest(AdoptFixture):
    platform = "darwin"

    def setUp(self):
        super().setUp()
        self.plist.parent.mkdir(parents=True)
        self.original = plist_for(self.checkout_b, self.state_dir)
        self.plist.write_bytes(self.original)

    def assert_launchd_untouched(self):
        self.assertFalse({"bootout", "bootstrap", "kickstart"} & set(self.verbs()), self.calls)
        self.assertEqual(self.plist.read_bytes(), self.original)

    def test_stop_leaves_other_checkouts_job_loaded(self):
        code, out = self.run_main("stop")
        self.assertEqual(code, 1, out)
        self.assertIn("orcboard stop --adopt", out)
        self.assert_launchd_untouched()

    def test_stop_with_adopt_boots_the_job_out(self):
        code, out = self.run_main("stop", "--adopt")
        self.assertEqual(code, 0, out)
        self.assertIn("bootout", self.verbs())

    def test_autostart_off_leaves_other_checkouts_plist_alone(self):
        code, out = self.run_main("autostart", "off")
        self.assertEqual(code, 1, out)
        self.assertIn("orcboard autostart off --adopt", out)
        self.assertTrue(self.plist.exists())
        self.assert_launchd_untouched()

    def test_autostart_on_does_not_rewrite_other_checkouts_plist(self):
        code, out = self.run_main("autostart", "on")
        self.assertEqual(code, 1, out)
        self.assertIn("orcboard autostart on --adopt", out)
        self.assert_launchd_untouched()

    def test_restart_without_adopt_is_still_refused(self):
        code, out = self.run_main("restart")
        self.assertEqual(code, 1, out)
        self.assertIn("orcboard restart --adopt", out)
        self.assert_launchd_untouched()


class OwnCheckoutTest(AdoptFixture):
    """自启配置指向 A 自己：`stop` 和今天一样直接停。"""

    def test_stop_own_service(self):
        for platform in ("linux", "darwin"):
            with self.subTest(platform=platform):
                self.calls.clear()
                with mock.patch.object(self.cli, "PLATFORM", platform):
                    if platform == "linux":
                        self.unit.parent.mkdir(parents=True, exist_ok=True)
                        self.unit.write_text(unit_for(self.checkout_a, self.state_dir), encoding="utf-8")
                        expected = ("systemctl", "stop", UNIT_NAME)
                    else:
                        self.unit.unlink(missing_ok=True)
                        self.plist.parent.mkdir(parents=True, exist_ok=True)
                        self.plist.write_bytes(plist_for(self.checkout_a, self.state_dir))
                        expected = ("launchctl", "bootout", f"{self.cli.DOMAIN}/orcboard")
                    code, out = self.run_main("stop")
                self.assertEqual(code, 0, out)
                self.assertIn(expected, self.calls)


class NoAutostartTest(AdoptFixture):
    """没有单元文件也没有 plist：`stop` 走 stop_by_hand，和今天一样。"""

    def test_stop_without_autostart_goes_by_hand(self):
        for platform in ("linux", "darwin"):
            with self.subTest(platform=platform):
                self.calls.clear()
                # macOS 上 launchd 没有这个任务：print 失败。
                failing_print = lambda *args: (self.calls.append(("launchctl", *args)) or  # noqa: E731
                                               subprocess.CompletedProcess(["launchctl", *args], 113, "", "not found"))
                with mock.patch.object(self.cli, "PLATFORM", platform), \
                        mock.patch.object(self.cli, "launchctl", failing_print):
                    code, out = self.run_main("stop")
                self.assertEqual(code, 0, out)
                self.assertIn("没有在运行。", out)
                self.assertFalse({"stop", "bootout"} & set(self.verbs()), self.calls)


if __name__ == "__main__":
    unittest.main()
