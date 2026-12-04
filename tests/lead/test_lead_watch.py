"""看守 `watch.py --once` 补漏测试（#161 评审修复）：herdr 不可用时保住工人记录，以及叫醒前后领队评论的判定。

脚本经 `tests.lead.test_base_watch.BaseCase` 的夹具跑 `watch.py --once`，只看退出码、标准输出行、
协作目录里的 `watch.json` 和假 GitHub 调用记录；不碰禁止修改的 `tests/lead/test_base_watch.py`。
"""

from datetime import timedelta
import unittest

from tests.lead.test_base_watch import (
    BLOCKED_TEXT,
    BaseCase,
    PR,
    REMOTE,
    REPO,
    STUCK_9001,
    ago,
    iso,
)
from tests.support import fake_github as fg
from tests.support import fake_herdr as fh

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


if __name__ == "__main__":
    unittest.main()
