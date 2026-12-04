"""tests/support/run.py 和 tests/support/clock.py：测试里起程序的唯一入口和统一计时（#74）。"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.support import clock
from tests.support.run import clear_fakes, fake_env, install_fake, run

REPO = Path(__file__).resolve().parent.parent
FAKE_BIN = REPO / "tools" / "fake-bin"
PRINT_ENV = [sys.executable, "-c", "import os,json;print(json.dumps(dict(os.environ)))"]
PRINT_PATH = [sys.executable, "-c", "import os;print(os.environ['PATH'])"]

# 假程序：把收到的参数、状态变量的值和它指着的文件的内容打成一行 JSON。
FAKE_SCRIPT = """\
import json, os, sys
state = os.environ.get("FAKE_HERDR_STATE")
content = open(state, encoding="utf-8").read() if state else None
print(json.dumps({"argv": sys.argv[1:], "state": state, "content": content}))
"""


def calls(name, *args):
    """起一个 Python 子进程，在里面按名字调 `name`，退出码照它的。"""
    code = f"import subprocess,sys;sys.exit(subprocess.call({[name, *args]!r}))"
    return [sys.executable, "-c", code]


class SupportRunTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="support-run-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def patch_environ(self, values):
        patcher = mock.patch.dict(os.environ, values)
        patcher.start()
        self.addCleanup(patcher.stop)

    def child_env(self, **kw):
        done = run(PRINT_ENV, cwd=self.tmp, **kw)
        self.assertEqual(done.code, 0, done.err)
        return json.loads(done.out)

    def fake_herdr(self):
        script = self.tmp / "fake_herdr.py"
        script.write_text(FAKE_SCRIPT, encoding="utf-8")
        state = self.tmp / "herdr-state.json"
        state.write_text('{"panes": []}', encoding="utf-8")
        directory = install_fake("herdr", script, "FAKE_HERDR_STATE", state)
        return directory, state

    # 环境

    def test_parent_variables_do_not_reach_the_child(self):
        self.patch_environ({
            "HERDR_PANE_ID": "w9:p9",
            "LEAD_PRIVACY": "1",
            "GIT_DIR": str(self.tmp / "elsewhere.git"),
            "ORCBOARD_DIRECT_TOKEN_X": "not-a-real-value",
        })
        env = self.child_env()
        # 只比名字：失败时不把子进程的整份环境打进（公开的）日志。
        leaked = [name for name in ("HERDR_PANE_ID", "LEAD_PRIVACY", "GIT_DIR", "ORCBOARD_DIRECT_TOKEN_X")
                  if name in env]
        self.assertEqual(leaked, [])

    def test_child_gets_the_fixed_variables(self):
        env = self.child_env()
        self.assertEqual(env["HOME"], os.environ["HOME"])
        self.assertEqual(env["LANG"], "C.UTF-8")
        self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")
        self.assertEqual(env["ORCBOARD_HOME"], str(REPO))
        self.assertEqual(env["ORCBOARD_NO_RAISE"], "1")
        self.assertEqual(env["GIT_AUTHOR_NAME"], "test")
        self.assertEqual(env["GIT_COMMITTER_NAME"], "test")
        self.assertEqual(env["GIT_AUTHOR_EMAIL"], "test@example.invalid")
        self.assertEqual(env["GIT_COMMITTER_EMAIL"], "test@example.invalid")

    def test_caller_env_reaches_the_child_unchanged(self):
        env = self.child_env(env={"A": "1", "HERDR_PANE_ID": "w1:p1", "LEAD_X": "1"})
        self.assertEqual(env["A"], "1")
        self.assertEqual(env["HERDR_PANE_ID"], "w1:p1")
        self.assertEqual(env["LEAD_X"], "1")

    def test_env_with_path_is_refused(self):
        with self.assertRaises(ValueError):
            run(PRINT_ENV, cwd=self.tmp, env={"PATH": "/x"})

    # PATH

    def test_path_order(self):
        parent_only = self.tmp / "parent-only-bin"
        parent_only.mkdir()
        self.patch_environ({"PATH": f"{parent_only}{os.pathsep}{os.environ['PATH']}"})
        first_dir, _ = self.fake_herdr()
        second_dir = install_fake("gh", self.tmp / "fake_gh.py", "FAKE_GH_STATE", self.tmp / "gh.json")
        given = self.tmp / "given-bin"
        given.mkdir()

        done = run(PRINT_PATH, cwd=self.tmp, path_first=[given])
        self.assertEqual(done.code, 0, done.err)
        parts = done.out.strip().split(os.pathsep)
        self.assertEqual(
            parts[:5],
            [str(given), str(first_dir), str(second_dir), str(FAKE_BIN), str(Path(sys.executable).parent)],
        )
        self.assertEqual(set(parts[5:]) - {"/usr/local/bin", "/usr/bin", "/bin"}, set())
        self.assertNotIn(str(parent_only), parts)

    def test_python3_in_the_child_is_the_test_interpreter(self):
        done = run(["sh", "-c", "python3 -c 'import sys;print(sys.executable)'"], cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        self.assertEqual(Path(done.out.strip()).resolve(), Path(sys.executable).resolve())

    # 假程序

    def test_install_fake_refuses_a_secret_looking_state_name(self):
        with self.assertRaises(ValueError):
            install_fake("herdr", self.tmp / "fake.py", "FAKE_TOKEN_STATE", self.tmp / "state.json")

    def test_fake_gets_its_arguments_and_state(self):
        _, state = self.fake_herdr()
        done = run(calls("herdr", "pane", "send", "two words", "--x=1"), cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        seen = json.loads(done.out)
        self.assertEqual(seen["argv"], ["pane", "send", "two words", "--x=1"])
        self.assertEqual(seen["state"], str(state))
        self.assertEqual(seen["content"], '{"panes": []}')

    def test_fake_env_matches_run_and_passes_the_guard(self):
        _, state = self.fake_herdr()
        done = run(PRINT_PATH, cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        env = fake_env()
        self.assertEqual(env["PATH"], done.out.strip())
        self.assertEqual(env["FAKE_HERDR_STATE"], str(state))

        result = subprocess.run(
            ["herdr", "list"],
            env={**os.environ, **fake_env()},
            capture_output=True,
            text=True,
            timeout=clock.COMMAND_TIMEOUT,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["argv"], ["list"])

    def test_after_clear_fakes_the_name_falls_to_fake_bin(self):
        whole_run_log = Path(os.environ["ORCBOARD_FAKE_BIN_LOG"])
        whole_run_before = whole_run_log.read_text(encoding="utf-8") if whole_run_log.exists() else ""
        own_log = self.tmp / "fake-bin.log"
        own_log.write_text("", encoding="utf-8")
        self.fake_herdr()

        clear_fakes()
        done = run(calls("herdr", "list"), cwd=self.tmp, env={"ORCBOARD_FAKE_BIN_LOG": str(own_log)})

        self.assertEqual(done.code, 97, done.err)
        self.assertEqual(own_log.read_text(encoding="utf-8").splitlines(), ["herdr list"])
        whole_run_after = whole_run_log.read_text(encoding="utf-8") if whole_run_log.exists() else ""
        self.assertEqual(whole_run_after, whole_run_before)
        self.assertEqual(whole_run_after, "")

    # 超时

    def test_timeout_fails_the_test_without_showing_path(self):
        self.fake_herdr()
        with self.assertRaises(AssertionError) as caught:
            run([sys.executable, "-c", "import time;time.sleep(5)"], cwd=self.tmp, timeout=0.2)
        message = str(caught.exception)
        self.assertIn(Path(sys.executable).name, message)
        self.assertNotIn(fake_env()["PATH"], message)
        self.assertNotIn(str(FAKE_BIN), message)


class ClockTest(unittest.TestCase):
    def test_relay_fast(self):
        names = [word for word in clock.RELAY_FAST if word.startswith("--")]
        for name in names:
            for word in ("window", "deadline", "timeout"):
                self.assertNotIn(word, name)
        values = dict(zip(clock.RELAY_FAST[::2], clock.RELAY_FAST[1::2]))
        self.assertEqual(
            sorted(values),
            ["--background-wait-cap", "--blocked-pane-changing-cap-seconds", "--blocked-recheck-seconds",
             "--poll-interval"],
        )
        self.assertEqual(float(values["--poll-interval"]), clock.POLL)
        self.assertEqual(clock.POLL, 0.05)
        # 默认值 45、900、5400 秒，乘 0.05 / 10。
        self.assertAlmostEqual(float(values["--blocked-recheck-seconds"]), 0.225)
        self.assertAlmostEqual(float(values["--blocked-pane-changing-cap-seconds"]), 4.5)
        self.assertAlmostEqual(float(values["--background-wait-cap"]), 27.0)


if __name__ == "__main__":
    unittest.main()
