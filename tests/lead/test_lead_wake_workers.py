"""醒来一轮里本工作区有同前缀工人时的 `watch: not running`（#156）。"""

import unittest

from tests.lead.test_base_watch import BaseCase, PREFIX, REPO, WATCH_NOT_RUNNING
from tests.support import fake_github as fg


class WakeWorkersWatchLineCase(BaseCase):
    def setUp(self):
        super().setUp()
        # wake.py 会调 cleanup.py 查同工作区工人对应的单号是否已结束，这里需放行假 gh。
        github = fg.new_world(self.tmp / "github" / "state.json", repo=REPO)
        fg.add_issue(github, 9002, title="编的单 9002")
        fg.install_fake_gh(github)

    def test_same_workspace_prefixed_worker_reports_watch_not_running(self):
        self.add_worker("w1", f"{PREFIX}-x9002")

        done = self.wake("w1")
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertIn(WATCH_NOT_RUNNING, done.out.splitlines())


if __name__ == "__main__":
    unittest.main()
