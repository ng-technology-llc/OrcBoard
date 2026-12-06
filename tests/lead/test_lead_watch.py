"""看守 `watch.py --once` 补漏测试（#161 评审修复）：herdr 不可用时保住工人记录，以及叫醒前后领队评论的判定。

脚本经 `tests.lead.test_base_watch.BaseCase` 的夹具跑 `watch.py --once`，只看退出码、标准输出行、
协作目录里的 `watch.json` 和假 GitHub 调用记录；不碰禁止修改的 `tests/lead/test_base_watch.py`。
"""

import contextlib
from datetime import timedelta
import io
import json
import os
from pathlib import Path
import shutil
import sys
import time
import types
import unittest
from unittest import mock

from orc.base import terminal
from tests.lead.test_base_watch import (
    BLOCKED_TEXT,
    PREFIX,
    BaseCase,
    PR,
    REMOTE,
    REPO,
    STUCK_9001,
    ago,
    iso,
)
from tests.support import fake_github as fg
from tests.support import fake_hc as fhc
from tests.support import fake_herdr as fh
from tests.support.run import fake_env, lead, run

SCRIPTS = Path(__file__).resolve().parents[2] / "skills" / "lead" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import watch  # noqa: E402

HERDR_UNAVAILABLE_LINE = "stuck: watch herdr 调不通，本轮没查工人"
UNHANDLED_9001_LINE = f"stuck: relay-9001 BLOCKED 未答：{BLOCKED_TEXT}"


class HerdrUnavailableCase(BaseCase):
    """读不到 herdr 时当「读不到」处理：报 `herdr 调不通`、不清空上一轮的工人记录、不重置计时。"""

    def test_herdr_down_reports_unavailable_and_keeps_worker_records(self):
        self.add_worker("w1", "orc-x9001", status="idle")
        self.write_relay(9001, {"issue": 9001, "step": "merged"})

        first = self.watch("w1")
        self.assertEqual(first.code, 0, first.out + first.err)
        self.assertEqual(first.out, "")
        self.age_workers(7)
        saved_workers = self.watch_json()["workers"]
        self.assertIn("orc-x9001", saved_workers)

        fh.set_down(self.herdr)
        down = self.watch("w1")
        self.assertEqual(down.code, 0, down.out + down.err)
        self.assertEqual(down.out.splitlines(), [HERDR_UNAVAILABLE_LINE])
        self.assertEqual(self.watch_json()["workers"], saved_workers)

        # herdr 恢复且屏幕未变时，累计计时接着算，不因刚才读不到而从头计时。
        self.age_workers(5)
        fh.set_down(self.herdr, False)
        recovered = self.watch("w1")
        self.assertEqual(recovered.code, 0, recovered.out + recovered.err)
        lines = recovered.out.splitlines()
        self.assertEqual(len(lines), 1, recovered.out)
        self.assertRegex(lines[0], STUCK_9001)


class WakeLeadCommentCase(BaseCase):
    """`judge_wake` 按 `createdAt` 区分叫醒前后的领队评论：叫醒前的仍报未处理，叫醒后的不再报。"""

    def setUp(self):
        super().setUp()
        self.git("remote", "add", "origin", REMOTE)
        self.github = fg.new_world(self.tmp / "github" / "state.json", repo=REPO)
        fg.add_issue(self.github, 9001, title="编的单 9001")
        fg.add_pr(
            self.github,
            PR,
            title="编的合并请求",
            head_ref="issue-9001",
            head_sha="0f1e2d3c4b5a69788796a5b4c3d2e1f00f1e2d3c",
            closes=[9001],
        )
        fg.install_fake_gh(self.github)
        self.woken_at = ago(15).replace(microsecond=0)
        fg.add_comment(
            self.github,
            9001,
            author="example-org",
            body="编的领队叫醒前评论：先按原方案检查",
            created_at=self.woken_at - timedelta(minutes=3),
        )
        fg.add_comment(
            self.github,
            9001,
            author="worker-1",
            body=BLOCKED_TEXT + "\n编的第二行",
            created_at=self.woken_at - timedelta(minutes=1),
        )
        self.write_relay(
            9001,
            {
                "issue": 9001,
                "step": "woken",
                "pr": PR,
                "stage_times": {"wakes": [{"reason": "blocked", "woken_at": iso(self.woken_at)}]},
            },
        )

    def test_comment_before_wake_still_reports_unhandled_wake(self):
        done = self.watch()
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(done.out.splitlines(), [UNHANDLED_9001_LINE])

    def test_comment_after_wake_clears_unhandled_wake(self):
        fg.add_comment(
            self.github,
            9001,
            author="example-org",
            body="编的领队叫醒后答复：改按方案二处理",
            created_at=self.woken_at + timedelta(minutes=2),
        )

        done = self.watch()
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(done.out, "")
        reads = [call["argv"] for call in fg.calls(self.github)]
        self.assertIn(["issue", "view", "9001", "--repo", REPO, "--json", "comments"], reads)
        self.assertIn(["pr", "view", str(PR), "--repo", REPO, "--json", "comments,headRefOid"], reads)


class CrossWorldWatchWakeCase(BaseCase):
    """watch.py 与 wake.py 的双世界隔离与跨世界项目对齐（#243）。"""

    def setUp(self):
        super().setUp()
        self.hc = self.tmp / "hc-state.json"
        fhc.init_state(self.hc)
        fhc.install_fake_hc(self.hc)

        fh.add_workspace(self.herdr, "w1", label="alpha", cwd=self.project)
        fh.add_workspace(self.herdr, "w2", label="alpha", cwd=self.project)
        self.add_worker("w1", "orc-x9001", status="working", with_workspace=False)
        self.add_worker("w2", "orc-x9002", status="idle", with_workspace=False)

        self.t_alpha = fhc.add_terminal(
            self.hc,
            str(self.project),
            tid="t1b",
            name="orc-x9003",
            template="claude",
            status="idle",
            labels={"orc.project": "alpha", "orc.managed": "1"},
            screen="idle screen\n",
        )
        fhc.add_terminal(
            self.hc,
            str(self.project),
            tid="t1v",
            name="orc-x9004",
            template="codex",
            status="working",
            labels={"orc.project": "beta", "orc.managed": "1"},
            screen="beta working\n",
        )

    def test_herdr_workspace_aligns_across_hc_shape_and_isolates_same_shape(self):
        done = self.watch("w1")
        self.assertEqual(done.code, 0, done.out + done.err)
        tracked = set(self.watch_json()["workers"])
        # w1 只认自己和跨形态同名项目的 hc 终端 orc-x9003；同为 w... 的 w2 与不同项目的 t1v 都不进。
        self.assertEqual(tracked, {"orc-x9001", "orc-x9003"})

        # 对 wake.py：只留 w2 里的 orc-x9002 与跨形态 alpha 的 orc-x9003，验证 w1 通过跨形态看到 orc-x9003。
        herdr_cross = fh.new_world(self.tmp / "herdr-w2-cross.json")
        fh.install_fake_herdr(herdr_cross)
        fh.add_workspace(herdr_cross, "w1", label="alpha", cwd=self.project)
        fh.add_workspace(herdr_cross, "w2", label="alpha", cwd=self.project)
        fh.add_tab(herdr_cross, "w2:t1", ws="w2", label="orc-x9002")
        fh.add_pane(herdr_cross, "w2:p1", tab="w2:t1", cwd=self.project, screen="idle\n")
        fh.add_agent(herdr_cross, "w2:p1", name="orc-x9002", status="idle")
        woken = self.wake("w1")
        self.assertEqual(woken.code, 0, woken.out + woken.err)
        self.assertIn("watch: not running", woken.out.splitlines())

        # 若移走 orc-x9003（t1v 只剩 beta），只剩同形态 w2 里的 alpha 工人 orc-x9002 与 beta 的 t1v，w1 不认领 w2。
        hc2 = self.tmp / "hc-only-other.json"
        fhc.init_state(hc2)
        fhc.install_fake_hc(hc2)
        fhc.add_terminal(
            hc2,
            str(self.project),
            tid="t1v",
            name="orc-x9004",
            template="codex",
            status="working",
            labels={"orc.project": "beta"},
        )
        woken_iso = self.wake("w1")
        self.assertEqual(woken_iso.code, 0, woken_iso.out + woken_iso.err)
        self.assertNotIn("watch: not running", woken_iso.out.splitlines())

    def test_hc_terminal_id_aligns_across_herdr_shape_and_excludes_other_hc_project(self):
        hc_env = self.env()
        hc_env["HC_TERMINAL_ID"] = self.t_alpha
        terminal._reset_hc_cooldown()
        done = lead("watch.py", "--prefix", "orc", "--coord-dir", self.coord, "--once", cwd=self.project, env=hc_env)
        self.assertEqual(done.code, 0, done.out + done.err)
        tracked = set(self.watch_json()["workers"])
        self.assertEqual(tracked, {"orc-x9001", "orc-x9002", "orc-x9003"})
        self.assertNotIn("orc-x9004", tracked)


class SelfInstalledSkillSyncCase(BaseCase):
    """#235 过渡兼容：本项目的领队技能由产品自装（托管标记 `managed_by == "orcboard"`）时，
    外部技能同步（`~/.ng-skill-sync`）对本仓库记下的全量失败、上机冒烟失败不再报；没有自装时照旧报。"""

    ROOTS = (".claude/skills", ".codex/skills", ".agents/skills")

    def setUp(self):
        super().setUp()
        self.git("commit", "--allow-empty", "-q", "-m", "编的提交")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        done = run(["git", "rev-parse", "HEAD"], cwd=self.project, env={"HOME": str(self.home)})
        self.assertEqual(done.code, 0, done.err)
        self.sha = done.out.strip()
        sync = self.home / ".ng-skill-sync"
        sync.mkdir()
        other = str(self.tmp / "other-project")
        (sync / "sources.json").write_text(json.dumps({"sources": {
            "demo": {"local": str(self.project)},
            "other": {"local": other},
        }}), encoding="utf-8")
        (sync / "full-gate.json").write_text(json.dumps({
            "current": {
                "commit": self.sha,
                "state": "failed",
                "layers": [{"name": "unit", "result": "passed"}, {"name": "smoke", "result": "failed"}],
                "reason": "编的原因：冒烟一层没过",
                "log": "logs/full-gate-1.log",
            },
        }), encoding="utf-8")
        (sync / "project-gates.json").write_text(json.dumps({"sources": {
            "demo": {
                "local": str(self.project),
                "failed": {"commit": self.sha, "reason": "编的原因：领队脚本起不来", "log": "logs/smoke-1.log"},
                "delivered_commit": "1" * 40,
            },
            "other": {
                "local": other,
                "failed": {"commit": "2" * 40, "reason": "别的项目", "log": "logs/smoke-2.log"},
            },
        }}), encoding="utf-8")
        self.full_gate_line = f"stuck: full-gate:{self.sha} 后台全量失败：提交 {self.sha[:8]}"
        self.smoke_line = f"stuck: project-gate:{self.sha} 领队技能上机冒烟没过：提交 {self.sha[:8]}"

    def self_install(self, rel, managed_by="orcboard"):
        lead_dir = self.home / rel / "lead"
        (lead_dir / "scripts").mkdir(parents=True, exist_ok=True)
        (lead_dir / "SKILL.md").write_text("---\nname: lead\n---\n", encoding="utf-8")
        marker = {
            "project_commit": self.sha,
            "content_hash": "sha256:" + "6d" * 32,
            "installed_at": "2026-12-03T10:00:00Z",
        }
        if managed_by is not None:
            marker["managed_by"] = managed_by
        (lead_dir / ".ng-managed.json").write_text(json.dumps(marker), encoding="utf-8")
        return lead_dir

    def sync_lines(self):
        (self.coord / "watch.json").unlink(missing_ok=True)
        done = self.watch()
        self.assertEqual(done.code, 0, done.out + done.err)
        return [
            line for line in done.out.splitlines()
            if line.startswith((self.full_gate_line, self.smoke_line))
        ]

    def test_self_installed_lead_silences_external_sync_alerts_for_this_repo(self):
        for rel in self.ROOTS:
            with self.subTest(root=rel):
                lead_dir = self.self_install(rel)
                try:
                    self.assertEqual(self.sync_lines(), [], f"领队技能已自装在 {rel}，仍报外部同步的告警")
                finally:
                    shutil.rmtree(self.home / rel.split("/")[0])
                self.assertFalse(lead_dir.exists())

        # 外部同步投递的（标记里没有 managed_by == "orcboard"）：照旧报，两样各一行。
        self.self_install(".claude/skills", managed_by=None)
        lines = self.sync_lines()
        self.assertEqual(len(lines), 2, lines)
        self.assertTrue(any(line.startswith(self.full_gate_line) for line in lines), lines)
        self.assertTrue(any(line.startswith(self.smoke_line) for line in lines), lines)

    def test_self_installed_orcboard_lead_does_not_silence_other_repo_alerts(self):
        # 构造一个 OrcBoard 检出并自装其提交哈希到 ~/.claude/skills/lead/.ng-managed.json
        orc_repo = self.tmp / "orcboard-repo"
        orc_repo.mkdir()
        orc_coord = orc_repo / ".scratch" / "coord"
        orc_coord.mkdir(parents=True)
        run(["git", "init", "-q"], cwd=orc_repo, env={"HOME": str(self.home)})
        (orc_repo / "orc" / "entry").mkdir(parents=True)
        (orc_repo / "orc" / "entry" / "skills.py").write_text("# entry skills\n", encoding="utf-8")
        run(["git", "add", "."], cwd=orc_repo, env={"HOME": str(self.home)})
        run(["git", "commit", "-q", "-m", "orc init"], cwd=orc_repo, env={"HOME": str(self.home)})
        run(["git", "update-ref", "refs/remotes/origin/main", "HEAD"], cwd=orc_repo, env={"HOME": str(self.home)})
        orc_sha = run(["git", "rev-parse", "HEAD"], cwd=orc_repo, env={"HOME": str(self.home)}).out.strip()

        # 自装标记记录 OrcBoard 的提交哈希，而非当前被监控外部项目 self.project 的提交哈希。
        lead_dir = self.home / ".claude" / "skills" / "lead"
        (lead_dir / "scripts").mkdir(parents=True, exist_ok=True)
        (lead_dir / "SKILL.md").write_text("---\nname: lead\n---\n", encoding="utf-8")
        (lead_dir / ".ng-managed.json").write_text(
            json.dumps({
                "managed_by": "orcboard",
                "project_commit": orc_sha,
                "content_hash": "sha256:" + "6d" * 32,
                "installed_at": "2026-12-03T10:00:00Z",
            }),
            encoding="utf-8",
        )

        sync = self.home / ".ng-skill-sync"
        now = ago(0)
        # 1. 非 OrcBoard 项目（self.project，没有 orc/entry/skills.py 且不包含 orc_sha）：不得被静音。
        bg_items = watch.background_pass(str(self.coord), now, home=sync)
        gate_items = watch.project_gate_pass(str(self.coord), home=sync)
        self.assertTrue(
            any(target == f"full-gate:{self.sha}" and kind == "failed" for target, kind, _ in bg_items),
            f"非 OrcBoard 项目的 full-gate 告警被自装 OrcBoard 静音了：{bg_items}",
        )
        self.assertTrue(
            any(target == f"project-gate:{self.sha}" and kind == "smoke_failed" for target, kind, _ in gate_items),
            f"非 OrcBoard 项目的 project-gate 告警被自装 OrcBoard 静音了：{gate_items}",
        )
        lines = self.sync_lines()
        self.assertEqual(len(lines), 2, lines)

        # 2. OrcBoard 自身检出（含 orc/entry/skills.py），即使标记中 project_commit 是别的 40 位提交，仍应静音。
        (lead_dir / ".ng-managed.json").write_text(
            json.dumps({
                "managed_by": "orcboard",
                "project_commit": "f" * 40,
                "content_hash": "sha256:" + "6d" * 32,
                "installed_at": "2026-12-03T10:00:00Z",
            }),
            encoding="utf-8",
        )
        (sync / "sources.json").write_text(json.dumps({"sources": {
            "demo": {"local": str(self.project)},
            "orc": {"local": str(orc_repo)},
        }}), encoding="utf-8")
        (sync / "full-gate.json").write_text(json.dumps({
            "current": {
                "commit": orc_sha,
                "state": "failed",
                "layers": [{"name": "smoke", "result": "failed"}],
                "reason": "编的原因：OrcBoard 自身全量",
                "log": "logs/orc-full.log",
            },
        }), encoding="utf-8")
        (sync / "project-gates.json").write_text(json.dumps({"sources": {
            "demo": {
                "local": str(self.project),
                "failed": {"commit": self.sha, "reason": "编的原因：外部项目冒烟", "log": "logs/demo.log"},
            },
            "orc": {
                "local": str(orc_repo),
                "failed": {"commit": orc_sha, "reason": "编的原因：OrcBoard 冒烟", "log": "logs/orc.log"},
            },
        }}), encoding="utf-8")
        self.assertEqual(watch.background_pass(str(orc_coord), now, home=sync), [])
        self.assertEqual(watch.project_gate_pass(str(orc_coord), home=sync), [])

        # 3. 非合法 40 位 sha（如 "HEAD"）写入非 OrcBoard 仓库的自装标记时，也不得误命中 commit_in_repo 而静音。
        (lead_dir / ".ng-managed.json").write_text(
            json.dumps({
                "managed_by": "orcboard",
                "project_commit": "HEAD",
                "content_hash": "sha256:" + "6d" * 32,
                "installed_at": "2026-12-03T10:00:00Z",
            }),
            encoding="utf-8",
        )
        self.assertTrue(watch.project_gate_pass(str(self.coord), home=sync))


class MergeBatchRemovedCase(BaseCase):
    """watch.py 去掉 90 秒合入等批窗口：MERGE_BATCH_SECONDS == 0.0、零睡眠返回且连续 scan_seen 不重复唤醒（#265）。"""

    def test_merge_batch_seconds_zero_and_wait_returns_without_sleeping(self):
        self.assertEqual(watch.MERGE_BATCH_SECONDS, 0.0)
        first = [("relay-9001", "merged_event", "merged: #9001 012345678")]
        sleep_calls = []
        clock_calls = []
        scan_calls = []

        def fake_scan():
            scan_calls.append(1)
            return []

        result = watch.wait_for_merge_batch(
            first,
            fake_scan,
            step=45.0,
            sleep=sleep_calls.append,
            clock=lambda: clock_calls.append(1) or 100.0,
        )
        self.assertEqual(result, first)
        self.assertIsNot(result, first)
        self.assertEqual(sleep_calls, [])
        self.assertEqual(clock_calls, [])
        self.assertEqual(scan_calls, [])

    def test_wait_for_merge_batch_keeps_positive_window_compatibility(self):
        first = [("relay-9001", "merged_event", "merged: #9001 012345678")]
        now = [0.0]
        sleeps = []
        more = [("relay-9002", "merged_event", "merged: #9002 abcdef012")]

        def fake_sleep(sec):
            sleeps.append(sec)
            now[0] += sec

        result = watch.wait_for_merge_batch(
            first,
            lambda: list(more) if len(sleeps) == 1 else [],
            step=10.0,
            window=15.0,
            sleep=fake_sleep,
            clock=lambda: now[0],
        )
        self.assertEqual(sleeps, [10.0, 5.0])
        self.assertEqual(result, [*first, *more])

    def test_consecutive_scan_seen_emits_merged_event_once(self):
        # 首次 scan_seen 建立 watch.json 基线。
        self.assertEqual(watch.scan_seen(str(self.coord), frozenset()), [])
        self.write_relay(9001, {"issue": 9001, "step": "merged", "merged_sha": "0123456789abcdef"})

        first = watch.scan_seen(str(self.coord), frozenset())
        self.assertEqual(first, [("relay-9001", "merged_event", "merged: #9001 012345678")])

        second = watch.scan_seen(str(self.coord), frozenset())
        self.assertEqual(second, [])

    def test_loop_mode_exits_immediately_on_merged_event_and_deduplicates_next_run(self):
        self.assertEqual(watch.scan_seen(str(self.coord), frozenset()), [])
        self.write_relay(9001, {"issue": 9001, "step": "merged", "merged_sha": "0123456789abcdef"})

        sleeps = []

        class _StopLoop(BaseException):
            pass

        argv = [
            "watch.py",
            "--prefix",
            "orc",
            "--coord-dir",
            str(self.coord),
            "--interval",
            "300",
            "--quick-interval",
            "45",
        ]
        env = {**self.env(), **fake_env()}
        fake_time_1 = types.SimpleNamespace(monotonic=time.monotonic, sleep=sleeps.append)
        fake_time_2 = types.SimpleNamespace(
            monotonic=time.monotonic,
            sleep=mock.Mock(side_effect=_StopLoop),
        )
        out1 = io.StringIO()
        prev_cwd = os.getcwd()
        os.chdir(self.project)
        try:
            with mock.patch.dict(os.environ, env, clear=False), \
                    mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(watch, "orphan_reason", return_value=""), \
                    mock.patch.object(watch, "time", fake_time_1), \
                    contextlib.redirect_stdout(out1):
                code = watch.main()

            self.assertEqual(code, 0)
            self.assertEqual(sleeps, [])
            self.assertEqual(out1.getvalue().splitlines(), ["merged: #9001 012345678"])

            out2 = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=False), \
                    mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(watch, "orphan_reason", return_value=""), \
                    mock.patch.object(watch, "time", fake_time_2), \
                    contextlib.redirect_stdout(out2):
                with self.assertRaises(_StopLoop):
                    watch.main()

            self.assertEqual(out2.getvalue(), "")
        finally:
            os.chdir(prev_cwd)


class WatchLockCleanupCase(BaseCase):
    """watch.lock 只由仍持锁的后台循环 watch.py 在退出时清掉；一次性运行与被替代退出不动别人的锁（#283）。"""

    RED_LINE = "wake: main-red c9c9c9c9c 编的失败：单元测试"

    def seed_seen(self):
        (self.coord / "watch.json").write_text(
            json.dumps({"seen_wakes": {}, "seen_merged": {}, "seen_red": {}}), encoding="utf-8"
        )

    def seed_seen_and_red(self):
        """watch.json 已有全空的 seen_* 基线，再放一个红标：下一轮快扫就报它并退出。"""
        self.seed_seen()
        (self.coord / "main-red").write_text(
            json.dumps({"last_sha": "c9" * 20, "failure": "编的失败：单元测试"}, ensure_ascii=False),
            encoding="utf-8",
        )

    def run_replaced_loop(self, new_owner):
        """后台循环跑完第一轮、等下一轮快扫时，一个新的 watch.py 认领了协作目录；返回 (退出码, 输出行, 等待次数)。"""
        sleeps = []

        class _StopLoop(BaseException):
            pass

        def take_over(seconds):
            sleeps.append(seconds)
            if len(sleeps) > 1:
                raise _StopLoop
            watch.claim_watch(str(self.coord), pid=new_owner)

        argv = [
            "watch.py", "--prefix", PREFIX, "--coord-dir", str(self.coord),
            "--interval", "300", "--quick-interval", "45",
        ]
        env = {**self.env(), **fake_env()}
        out = io.StringIO()
        prev_cwd = os.getcwd()
        os.chdir(self.project)
        try:
            with mock.patch.dict(os.environ, env, clear=False), \
                    mock.patch.object(sys, "argv", argv), \
                    mock.patch.object(watch, "orphan_reason", return_value=""), \
                    mock.patch.object(watch, "time", types.SimpleNamespace(monotonic=time.monotonic, sleep=take_over)), \
                    contextlib.redirect_stdout(out):
                code = watch.main()
        finally:
            os.chdir(prev_cwd)
        return code, out.getvalue().splitlines(), sleeps

    def test_watch_lock_is_removed_only_by_its_loop_mode_owner(self):
        lock = self.coord / "watch.lock"

        with self.subTest(run="--interval 1 叫醒退出"):
            self.seed_seen_and_red()
            done = lead(
                "watch.py", "--prefix", PREFIX, "--coord-dir", self.coord,
                "--interval", "1", "--quick-interval", "0.2",
                cwd=self.project, env=self.env(),
            )
            self.assertEqual(done.code, 0, done.out + done.err)
            self.assertEqual(done.out.splitlines(), [self.RED_LINE])
            self.assertFalse(lock.exists(), "后台循环正常叫醒退出后仍留着自己的 watch.lock")

        for extra in (["--once"], ["--interval", "0"]):
            with self.subTest(run=" ".join(extra)):
                self.seed_seen_and_red()
                lock.write_text("424242\n", encoding="utf-8")
                done = lead(
                    "watch.py", "--prefix", PREFIX, "--coord-dir", self.coord, *extra,
                    cwd=self.project, env=self.env(),
                )
                self.assertEqual(done.code, 0, done.out + done.err)
                self.assertEqual(done.out.splitlines(), [self.RED_LINE])
                self.assertEqual(lock.read_text(encoding="utf-8"), "424242\n")

        with self.subTest(run="被新的 watch.py 替代后退出"):
            (self.coord / "main-red").unlink(missing_ok=True)
            self.seed_seen()
            new_owner = 424243 if os.getpid() != 424243 else 424244
            code, lines, sleeps = self.run_replaced_loop(new_owner)
            self.assertEqual(code, 0)
            self.assertEqual(sleeps, [45.0])
            self.assertEqual(lines, [f"watch: replaced by {new_owner}"])
            self.assertEqual(lock.read_text(encoding="utf-8"), f"{new_owner}\n")

if __name__ == "__main__":
    unittest.main()
