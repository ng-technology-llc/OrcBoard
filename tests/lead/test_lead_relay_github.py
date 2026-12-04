"""接力起 gh 经底座的唯一入口 `Relay.gh`，被限额时按用光的那几类里最晚的恢复时间等（#150）。

接力对象是真的 `relay.Relay`，在测试进程里建（照 `test_lead_relay.py` 的 `WorkerTabTest`）。世界是 #55 的
假 GitHub：`install_fake_gh` 装好，环境整个换成 `run.fake_env()` 加一个临时 `HOME`，不带任何 `HERDR_*`、
`LEAD_*`。只有时钟和睡是假的：`clock` 读的是 `self.now`，`sleep` 记下秒数并把 `self.now` 往前推。
假 GitHub 设成用光以后不会自己恢复，要恢复就在第一次睡完以后 `set_quota` 回去。

防空转：假时钟数自己被读了几次，只有让时间往前走的 `sleep`（秒数大于 0）才清零；两次这样的 `sleep` 之间
读超过 20 次就抛 `Spinning`（`AssertionError` 的子类），用例变红、不挂住。不设总读数上限：正确的实现
要睡满约 65 次才叫醒领队。睡的总秒数超过叫醒上限的两倍也抛 `Spinning`：一直睡、一直重试、永远不叫醒的
实现（比如读不到额度也再等一轮）同样变红、不挂住；正确的实现一次调用最多睡满一个叫醒上限。

入口 `Relay.gh` 和接力上的 `relay.github` 是这张单新加的，今天没有：用到它们的用例先断言它们在，今天停在
这一步变红。`run_cmd` 的 gh 那一支（第 4 步）在今天的代码上就能跑：今天按 `graphql` 的重置时间睡 3600 秒，
重置时间已过时一次不睡、一直重试。
"""

import argparse
import contextlib
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import readonly
from tests.support import fake_github
from tests.support import run

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "skills" / "lead" / "scripts"
SHIM = SCRIPTS / "shim"

sys.path.insert(0, str(SCRIPTS))
import relay  # noqa: E402

# 两次让时间往前走的 sleep 之间最多读几次时钟。正确的实现两次睡之间只读几次。
MAX_READS_BETWEEN_SLEEPS = 20
# 接力的两个常量照单子写成定值：GITHUB_QUOTA_RETRY_INTERVAL（60 秒）、GITHUB_RATE_LIMIT_WAKE_SECONDS（65 分钟）。
RETRY_INTERVAL = 60.0
WAKE_AFTER = 3900.0
# 一次调用睡的总秒数的上限：叫醒上限的两倍。
MAX_TOTAL_SLEEP = 2 * WAKE_AFTER
# 被测的那一次读：取运行 5 的作业，扣 `core`。
RUN_VIEW = ["run", "view", "5", "--json", "jobs"]


class Spinning(AssertionError):
    """两次让时间往前走的 sleep 之间读时钟超过上限，或一直睡下去不叫醒：接力在空转。"""


class RelayGitHubCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-relay-github-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()

        self.github = fake_github.new_world(self.tmp / "github" / "state.json")
        fake_github.add_run(
            self.github, 5, name="ci", head_sha=hashlib.sha1(b"issue-7 head 1").hexdigest(),
            branch="issue-7", event="pull_request", jobs=[("test", "success"), ("drive", "success")])
        fake_github.add_run(
            self.github, 6, name="ci", head_sha=hashlib.sha1(b"issue-8 head 1").hexdigest(),
            branch="issue-8", event="pull_request", jobs=[("test", "failure"), ("drive", "success")])
        fake_github.install_fake_gh(self.github)

        env = {"HOME": str(self.home), "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1", **run.fake_env()}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

        # 假 GitHub 没设的额度，重置时间是真时间加一小时；假时钟从当前时间取整开始。
        self.now = float(int(time.time()))
        self.reads = 0
        self.slept = []
        self.after_first_sleep = None

    # ---- 假时间

    def clock(self):
        self.reads += 1
        if self.reads > MAX_READS_BETWEEN_SLEEPS:
            raise Spinning(f"clock read {self.reads} times between two sleeps; slept so far {self.slept}")
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        if seconds > 0:
            self.now += seconds
            self.reads = 0
        if sum(self.slept) > MAX_TOTAL_SLEEP:
            raise Spinning(f"slept {sum(self.slept)} seconds in {len(self.slept)} sleeps without waking the lead")
        if len(self.slept) == 1 and self.after_first_sleep is not None:
            self.after_first_sleep()

    def restore_after_first_sleep(self, *kinds):
        def restore():
            for kind in kinds:
                fake_github.set_quota(self.github, kind, remaining=5000, reset=int(self.now) + 3600)
        self.after_first_sleep = restore

    # ---- 接力

    def make_relay(self, dispatch):
        base = self.tmp / "relay"
        self.repo = base / "storefront"
        coord = base / "coord"
        worktrees = base / "worktrees"
        for directory in (self.repo, coord, worktrees / "orc-x7"):
            directory.mkdir(parents=True, exist_ok=True)
        (coord / "dispatch.json").write_text(json.dumps(dispatch, indent=2), encoding="utf-8")
        args = argparse.Namespace(
            issue=7, prefix="orc", repo=self.repo, target="dev", worktree_root=worktrees, risk="high",
            impl_agent="", impl_account="", impl_model="", impl_effort="", pin=None, pick=None,
            start="test-writer", max_rounds=2, coord_dir=coord, workspace="w1", poll_interval=10.0,
            dispatch_max_retries=12,
        )
        runner = relay.Relay(args)
        runner.clock = self.clock
        runner.sleep = self.sleep
        return runner

    def entry(self, runner):
        """这张单新加的入口 `Relay.gh`。"""
        gh = getattr(runner, "gh", None)
        self.assertTrue(callable(gh), "接力还没有经底座起 gh 的入口 Relay.gh")
        return gh

    def base(self):
        """接力导入的底座 GitHub 口子 `relay.github`。"""
        github = getattr(relay, "github", None)
        self.assertIsNotNone(github, "接力还没有导入底座的 GitHub 口子（relay.github）")
        return github

    def run_views(self):
        return [call for call in fake_github.calls(self.github) if call["argv"][:3] == ["run", "view", "5"]]

    def assert_jobs(self, stdout):
        """重试成功以后拿到的是运行 5 真实的作业。"""
        self.assertEqual([job["name"] for job in json.loads(stdout)["jobs"]], ["test", "drive"])

    def shim(self):
        """临时目录里的一份外壳目录，`gh`、`git` 拷自检出。"""
        directory = self.tmp / "copy" / "scripts" / "shim"
        directory.mkdir(parents=True)
        for name in ("gh", "git"):
            shutil.copy2(SHIM / name, directory / name)
            (directory / name).chmod(0o755)
        return directory

    def record_calls(self):
        """把 `relay.github.call` 换成记账的替身：记下参数，回一次成功。"""
        github = self.base()
        recorded = []

        def fake_call(*args, **kwargs):
            argv = args[0] if args else kwargs.pop("argv")
            recorded.append({**kwargs, "argv": tuple(argv)})
            return github.Result(argv=tuple(argv), returncode=0, stdout="", stderr="", kind=None)

        patcher = mock.patch.object(github, "call", fake_call)
        patcher.start()
        self.addCleanup(patcher.stop)
        return recorded


class RateLimitWaitTest(RelayGitHubCase):
    """第 3 步：被限时两类额度都读，等用光的里最晚的重置时间，至少 60 秒，一次调用最多等 65 分钟。"""

    def test_waits_until_core_reset(self):
        """`core` 十分钟后恢复、`graphql` 没用光：只等到 `core` 的重置时间，不按 `graphql` 的等一小时。
        只读 `graphql` 的实现（今天的等法）睡 3600 秒，这条变红。"""
        fake_github.set_quota(self.github, "core", remaining=0, reset=int(self.now) + 600)
        self.restore_after_first_sleep("core")
        runner = self.make_relay({})
        gh = self.entry(runner)

        res = gh(list(RUN_VIEW))

        self.assertEqual(res.returncode, 0, res.stderr)
        self.assert_jobs(res.stdout)
        self.assertTrue(600 <= sum(self.slept) <= 660, f"睡了 {self.slept}")
        self.assertEqual(len(self.run_views()), 2, self.run_views())

    def test_no_spin_after_reset(self):
        """重置时间已过、请求却一直被限：每次至少睡 60 秒，睡满 65 分钟以 `github-rate-limit` 叫醒领队。
        重置时间已过就立刻重试的实现在两次睡之间读到第 21 次时钟，这条变红。"""
        fake_github.set_quota(self.github, "core", remaining=0, reset=int(self.now) - 10)
        fake_github.set_quota(self.github, "graphql", remaining=5000, reset=int(self.now) - 10)
        runner = self.make_relay({})
        gh = self.entry(runner)
        printed = io.StringIO()

        with contextlib.redirect_stdout(printed), self.assertRaises(SystemExit) as stopped:
            gh(list(RUN_VIEW))

        self.assertNotIn(stopped.exception.code, (0, None))
        woke = [line for line in printed.getvalue().splitlines() if line.startswith("wake: github-rate-limit")]
        self.assertEqual(len(woke), 1, printed.getvalue())
        self.assertTrue(self.slept, "一次都没睡")
        self.assertTrue(all(seconds >= RETRY_INTERVAL for seconds in self.slept), f"睡了 {self.slept}")
        self.assertGreaterEqual(sum(self.slept), WAKE_AFTER)
        self.assertLessEqual(len(self.run_views()), WAKE_AFTER / RETRY_INTERVAL + 2)

    def test_waits_for_the_later_of_both_spent(self):
        """两类都用光：等到两者里较晚的重置时间（20 分钟），不是较早的（10 分钟）。
        把「最晚」写成「最早」的实现只睡 600 秒，这条变红。"""
        fake_github.set_quota(self.github, "core", remaining=0, reset=int(self.now) + 600)
        fake_github.set_quota(self.github, "graphql", remaining=0, reset=int(self.now) + 1200)
        self.restore_after_first_sleep("core", "graphql")
        runner = self.make_relay({})
        gh = self.entry(runner)

        res = gh(list(RUN_VIEW))

        self.assertEqual(res.returncode, 0, res.stderr)
        self.assert_jobs(res.stdout)
        self.assertTrue(1200 <= sum(self.slept) <= 1260, f"睡了 {self.slept}")

    def test_none_spent_waits_one_interval(self):
        """被限了、读额度时两类却都没用光（二级限流一类）：只等一次重试间隔 60 秒，不按重置时间（半小时后）等。"""
        github = self.base()
        fake_github.set_quota(self.github, "core", remaining=0)
        self.restore_after_first_sleep("core")
        reset = self.now + 1800

        def not_spent(*_args, **_kwargs):
            return github.Quota(remaining=4000, limit=5000, used=1000, reset=reset)

        runner = self.make_relay({})
        gh = self.entry(runner)
        with mock.patch.object(github, "quota", side_effect=not_spent):
            res = gh(list(RUN_VIEW))

        self.assertEqual(res.returncode, 0, res.stderr)
        self.assert_jobs(res.stdout)
        self.assertEqual(self.slept, [RETRY_INTERVAL])

    def test_quota_unreadable_gives_back_failure(self):
        """读不到额度：不等、不重试，把被限的那次结果交回调用方。"""
        github = self.base()
        fake_github.set_quota(self.github, "core", remaining=0)
        runner = self.make_relay({})
        gh = self.entry(runner)

        with mock.patch.object(github, "quota", side_effect=github.GitHubError("x", "failed")):
            res = gh(list(RUN_VIEW))

        self.assertNotEqual(res.returncode, 0)
        self.assertIn("API rate limit", res.stderr)
        self.assertEqual(self.slept, [])
        self.assertEqual(len(self.run_views()), 1, self.run_views())


class RunCmdRateLimitTest(RelayGitHubCase):
    """第 4 步：其余读还经 `run_cmd` 的 gh 那一支，它换上同一个等法以后也不再等错类、不再空转。"""

    def test_run_cmd_gh_waits_until_core_reset(self):
        """经 `run_cmd` 起的 gh：`core` 十分钟后恢复，只等十分钟。今天按 `graphql` 的重置时间睡 3600 秒。"""
        fake_github.set_quota(self.github, "core", remaining=0, reset=int(self.now) + 600)
        self.restore_after_first_sleep("core")
        runner = self.make_relay({})

        res = runner.run_cmd(["gh", *RUN_VIEW])

        self.assertEqual(res.returncode, 0, res.stderr)
        self.assert_jobs(res.stdout)
        self.assertTrue(600 <= sum(self.slept) <= 660, f"睡了 {self.slept}")
        self.assertEqual(len(self.run_views()), 2, self.run_views())

    def test_run_cmd_gh_no_spin_after_reset(self):
        """经 `run_cmd` 起的 gh：重置时间已过、一直被限，每次至少睡 60 秒，睡满 65 分钟叫醒领队。
        今天一次不睡、一直重试，在两次睡之间读到第 21 次时钟。"""
        fake_github.set_quota(self.github, "core", remaining=0, reset=int(self.now) - 10)
        fake_github.set_quota(self.github, "graphql", remaining=5000, reset=int(self.now) - 10)
        runner = self.make_relay({})
        printed = io.StringIO()

        with contextlib.redirect_stdout(printed), self.assertRaises(SystemExit) as stopped:
            runner.run_cmd(["gh", *RUN_VIEW])

        self.assertNotIn(stopped.exception.code, (0, None))
        woke = [line for line in printed.getvalue().splitlines() if line.startswith("wake: github-rate-limit")]
        self.assertEqual(len(woke), 1, printed.getvalue())
        self.assertTrue(self.slept, "一次都没睡")
        self.assertTrue(all(seconds >= RETRY_INTERVAL for seconds in self.slept), f"睡了 {self.slept}")
        self.assertGreaterEqual(sum(self.slept), WAKE_AFTER)
        self.assertLessEqual(len(self.run_views()), WAKE_AFTER / RETRY_INTERVAL + 2)


class GuardEnvTest(RelayGitHubCase):
    """第 2 步：入口经 `github.call` 起 gh；项目要求拦截时叠上拦截环境，不要求时继承当前进程。"""

    def test_gh_carries_guard_env(self):
        """要求拦截：交给 `call` 的环境是当前进程环境叠上 `LEAD_PRIVACY` 和以外壳目录打头的 `PATH`。
        不论拦不拦都给 None 的实现让合并、关单这些写不经守卫，这条变红。"""
        runner = self.make_relay({"privacy": "required"})
        shim = self.shim()
        with mock.patch.object(relay.lead_roles, "SHIM_DIR", shim):
            runner.load_guard_env()
        gh = self.entry(runner)
        recorded = self.record_calls()

        gh(["issue", "comment", "7", "--body", "x"])

        self.assertEqual(len(recorded), 1, recorded)
        call = recorded[0]
        self.assertEqual(call["argv"], ("issue", "comment", "7", "--body", "x"))
        env = call.get("env")
        self.assertIsNotNone(env, "要求拦截时交给 call 的 env 不许是 None")
        self.assertEqual(env.get("LEAD_PRIVACY"), "required")
        self.assertEqual(env["PATH"].split(os.pathsep)[0], str(shim))
        self.assertEqual(env.get("HOME"), str(self.home))
        rest = {key: value for key, value in env.items() if key not in ("LEAD_PRIVACY", "PATH")}
        expected = {key: value for key, value in os.environ.items() if key not in ("LEAD_PRIVACY", "PATH")}
        self.assertEqual(rest, expected, "当前进程环境里别的键要原样带上")

    def test_gh_without_guard_inherits(self):
        """不要求拦截：交给 `call` 的环境是 None，子进程继承当前进程。"""
        runner = self.make_relay({})
        runner.load_guard_env()
        gh = self.entry(runner)
        recorded = self.record_calls()

        gh(["issue", "comment", "7", "--body", "x"])

        self.assertEqual(len(recorded), 1, recorded)
        self.assertIsNone(recorded[0].get("env"), "不要求拦截时子进程继承当前进程环境")

    def test_gh_sets_no_timeout(self):
        """入口不给 gh 设超时（`timeout=None`）：底座默认 60 秒，会把久的 `pr merge` 掐断。"""
        runner = self.make_relay({})
        runner.load_guard_env()
        gh = self.entry(runner)
        recorded = self.record_calls()

        gh(["pr", "merge", "12", "--squash", "--match-head-commit", hashlib.sha1(b"issue-7 head 1").hexdigest()])

        self.assertEqual(len(recorded), 1, recorded)
        self.assertIn("timeout", recorded[0], "要明确交 timeout=None 给 call，不用底座默认的 60 秒")
        self.assertIsNone(recorded[0]["timeout"])


class ConditionalReadTest(RelayGitHubCase):
    """接力条件读与读额度透传拦截环境、跨进程共享缓存时按本进程见过 ETag 判变化。"""

    def setUp(self):
        super().setUp()
        fake_github.add_issue(self.github, 7, title="Seven", body="seven body")

    def test_states(self):
        runner = self.make_relay({})
        first = runner.github_conditional_get("repos/example-org/demo/issues/7")
        second = runner.github_conditional_get("repos/example-org/demo/issues/7")
        missing = runner.github_conditional_get("repos/example-org/demo/issues/99")
        marker1 = runner.github_update_marker("issue", 7)
        marker2 = runner.github_update_marker("issue", 7)
        missing_marker = runner.github_update_marker("issue", 99)

        self.assertEqual(first[0], "changed")
        self.assertEqual(json.loads(first[1])["title"], "Seven")
        self.assertEqual(second, ("unchanged", None))
        self.assertEqual(missing, ("failed", None))
        self.assertIsNotNone(marker1)
        self.assertEqual(marker1, marker2)
        self.assertIsNone(missing_marker)
        self.assertEqual(
            [call["http"] for call in fake_github.calls(self.github)],
            [200, 304, 404, 200, 304, 404],
        )

    def test_two_relays_on_one_head(self):
        head = hashlib.sha1(b"shared ci head").hexdigest()
        fake_github.add_pr(
            self.github,
            8,
            title="Closed PR",
            head_ref="issue-8",
            head_sha=head,
            state="CLOSED",
            checks=[("test", "in_progress", None)],
        )
        relay_x = self.make_relay({})
        relay_y = self.make_relay({})

        self.assertEqual(relay_x._ci_probe_changed(head), (True, False))
        self.assertEqual(relay_y._ci_probe_changed(head), (True, False))
        self.assertEqual(relay_x._ci_probe_changed(head), (False, False))

        fake_github.add_pr(
            self.github,
            9,
            title="Open PR",
            head_ref="issue-9",
            head_sha=head,
            checks=[("test", "completed", "success")],
        )

        self.assertEqual(relay_y._ci_probe_changed(head), (True, False))
        self.assertEqual(relay_x._ci_probe_changed(head), (True, False))
        self.assertEqual(relay_x._ci_probe_changed(head), (False, False))

    def test_quota_read_carries_guard_env(self):
        runner = self.make_relay({"privacy": "required"})
        shim = self.shim()
        with mock.patch.object(relay.lead_roles, "SHIM_DIR", shim):
            runner.load_guard_env()
        github = self.base()
        seen_envs = []

        def fake_quota(resource="graphql", *, timeout=github.GH_TIMEOUT, env=None):
            seen_envs.append(env)
            raise github.GitHubError("x", "failed")

        with mock.patch.object(github, "quota", fake_quota):
            self.assertIs(runner._github_rate_limit_waiter(["run", "view", "5"])(None), False)

        self.assertTrue(seen_envs)
        for env in seen_envs:
            self.assertIsNotNone(env)
            self.assertEqual(env.get("LEAD_PRIVACY"), "required")
            self.assertEqual(env["PATH"].split(os.pathsep)[0], str(shim))

    def test_conditional_read_carries_guard_env(self):
        runner = self.make_relay({"privacy": "required"})
        shim = self.shim()
        with mock.patch.object(relay.lead_roles, "SHIM_DIR", shim):
            runner.load_guard_env()
        recorded = self.record_calls()

        self.assertEqual(runner.github_conditional_get("repos/example-org/demo/issues/7"), ("failed", None))
        self.assertIsNone(runner.github_update_marker("issue", 7))

        self.assertEqual(len(recorded), 2, recorded)
        for call in recorded:
            env = call.get("env")
            self.assertIsNotNone(env, "要求拦截时条件读交给 call 的 env 不许是 None")
            self.assertEqual(env.get("LEAD_PRIVACY"), "required")
            self.assertEqual(env["PATH"].split(os.pathsep)[0], str(shim))
            cwd = call.get("cwd")
            self.assertIsNotNone(cwd, "条件读交给 call 的 cwd 不许是 None")
            self.assertEqual(Path(cwd).resolve(), runner.repo)

    def test_weak_etag_304_without_w_prefix_is_unchanged(self):
        """真 GitHub 在 200 时回 `W/\"...\"`、304 时回不带 `W/` 的 `\"...\"`：弱比较判为未变。"""
        gh_dir = self.tmp / "weak-etag-gh"
        gh_dir.mkdir()
        gh_script = gh_dir / "gh"
        gh_script.write_text(
            "#!/bin/sh\n"
            "for arg in \"$@\"; do\n"
            "  if [ \"$arg\" = 'If-None-Match: W/\"tag-7\"' ]; then\n"
            "    printf 'HTTP/2.0 304 Not Modified\\r\\nETag: \"tag-7\"\\r\\n\\r\\n'\n"
            "    printf 'gh: HTTP 304\\n' >&2\n"
            "    exit 1\n"
            "  fi\n"
            "done\n"
            "printf 'HTTP/2.0 200 OK\\r\\nContent-Type: application/json\\r\\nETag: W/\"tag-7\"\\r\\n\\r\\n{\"title\":\"Seven\"}'\n",
            encoding="utf-8",
        )
        gh_script.chmod(0o755)

        runner = self.make_relay({})
        with mock.patch.dict(os.environ, {"PATH": f"{gh_dir}{os.pathsep}{os.environ['PATH']}"}):
            first = runner.github_conditional_get("repos/example-org/demo/issues/7")
            second = runner.github_conditional_get("repos/example-org/demo/issues/7")
            third = runner.github_conditional_get("repos/example-org/demo/issues/7")

        self.assertEqual(first, ("changed", '{"title":"Seven"}'))
        self.assertEqual(second, ("unchanged", None))
        self.assertEqual(third, ("unchanged", None))

    def test_conditional_get_logs_status_without_body_and_reraises_fatal(self):
        runner = self.make_relay({})
        runner.github_conditional_get("repos/example-org/demo/issues/7")
        runner.github_conditional_get("repos/example-org/demo/issues/7")
        runner.github_conditional_get("repos/example-org/demo/issues/99")

        log_text = runner.log_file.read_text(encoding="utf-8")
        self.assertIn("conditional get repos/example-org/demo/issues/7: 200", log_text)
        self.assertIn("conditional get repos/example-org/demo/issues/7: 304", log_text)
        self.assertIn("conditional get repos/example-org/demo/issues/99: not_found", log_text)
        self.assertNotIn("seven body", log_text)

        fake_github.set_quota(self.github, "core", remaining=0)
        self.assertEqual(
            runner.github_conditional_get("repos/example-org/demo/issues/99"),
            ("failed", None),
        )
        self.assertIn(
            "conditional get repos/example-org/demo/issues/99: rate_limited",
            runner.log_file.read_text(encoding="utf-8"),
        )

        github = self.base()
        broken_dir = self.tmp / "broken-gh"
        broken_dir.mkdir()
        broken_gh = broken_dir / "gh"
        broken_gh.write_text("#!/nonexistent/interpreter\n", encoding="utf-8")
        broken_gh.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(broken_dir)}):
            with self.assertRaises(github.GitHubError) as caught_missing:
                runner.github_conditional_get("repos/example-org/demo/issues/7")
        self.assertEqual(caught_missing.exception.kind, "missing")

        refusal = readonly.ReadOnlyRefused("readonly: refused gh api")
        with mock.patch.object(readonly, "check_exec", side_effect=refusal):
            with self.assertRaises(github.GitHubError) as caught_ro:
                runner.github_conditional_get("repos/example-org/demo/issues/7")
        self.assertEqual(caught_ro.exception.kind, "readonly")


class ReadThroughEntryTest(RelayGitHubCase):
    """接力其余读 gh 经 `Relay.gh` 走底座，`_red_log_commands` 返回不含开头 `gh` 的参数（#152）。"""

    def test_red_log_commands_without_gh(self):
        """已结束的失败运行：`_red_log_commands` 返回不含开头 `gh` 的参数（今天带着 `gh`，这条变红）。"""
        runner = relay.Relay.__new__(relay.Relay)
        self.assertEqual(
            runner._red_log_commands([{"conclusion": "failure", "databaseId": 5}]),
            [["run", "view", "5", "--log-failed"]],
        )

    def test_in_progress_red_log_commands_and_read_red_failure_through_entry(self):
        """未结束运行里的失败作业和 `_read_red_failure` 全部经 `Relay.gh` 读，命令不带开头 `gh`。"""
        runner = self.make_relay({})

        for args in (
            ["git", "init", "-q", "-b", "main"],
            ["git", "config", "commit.gpgsign", "false"],
        ):
            done = run.run(args, cwd=runner.repo)
            self.assertEqual(done.code, 0, done.err)
        (runner.repo / "tests").mkdir()
        (runner.repo / "tests" / "test_demo.py").write_text("# demo test\n", encoding="utf-8")
        (runner.repo / "src.py").write_text("# app\n", encoding="utf-8")
        for args in (
            ["git", "add", "tests/test_demo.py", "src.py"],
            ["git", "commit", "-q", "-m", "init"],
        ):
            done = run.run(args, cwd=runner.repo)
            self.assertEqual(done.code, 0, done.err)
        head = run.run(["git", "rev-parse", "HEAD"], cwd=runner.repo).out.strip()

        fake_github.add_pr(
            self.github, 12, title="Demo PR", head_ref="issue-7", head_sha=head, files=["src.py"],
        )
        fake_github.add_run(
            self.github, 17, name="ci", head_sha=head, branch="issue-7", event="pull_request",
            status="in_progress", conclusion="", jobs=[("test", "failure"), ("drive", "")],
            log_failed="FAIL: test_demo (tests/test_demo.py)\n",
        )

        orig_run_cmd = runner.run_cmd

        def fail_on_gh(cmd, *args, **kwargs):
            if cmd and cmd[0] == "gh":
                self.fail(f"不应再经 run_cmd 起 gh：{cmd}")
            return orig_run_cmd(cmd, *args, **kwargs)

        runner.run_cmd = fail_on_gh

        job_id = fake_github.load(self.github)["runs"]["17"]["attempts"]["1"]["jobs"][0]["id"]
        self.assertEqual(
            runner._red_log_commands([{"conclusion": "", "databaseId": 17}]),
            [["api", "--allow-escape-sequences", f"repos/{{owner}}/{{repo}}/actions/jobs/{job_id}/logs"]],
        )
        self.assertEqual(
            runner._read_red_failure(12, head),
            (["tests/test_demo.py"], ["tests/test_demo.py"], {"src.py"}),
        )

    def test_repo_name_through_entry(self):
        """`get_repo_name_with_owner` 经 `Relay.gh` 读假 GitHub，不走 `run_cmd`。"""
        runner = self.make_relay({})
        runner.run_cmd = lambda cmd, *_args, **_kwargs: self.fail(f"不应再经 run_cmd 起命令：{cmd}")

        self.assertEqual(runner.get_repo_name_with_owner(), "example-org/demo")


if __name__ == "__main__":
    unittest.main()
