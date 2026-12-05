"""接力与看守经 `relay.github.comment_time` 用的是底座 `orc.base.github.comment_time`（#127、#212）。

函数本身的行为由 `tests/test_base_github.py` 的 `CommentTimeTest` 覆盖，这里只守两处指向同一个对象。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "skills" / "lead" / "scripts"

if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import relay  # noqa: E402
import watch  # noqa: E402
from orc.base import github  # noqa: E402


class CommentTimeSameObjectTest(unittest.TestCase):
    def test_relay_uses_base_comment_time(self):
        self.assertIs(relay.github.comment_time, github.comment_time)

    def test_watch_uses_base_comment_time_via_relay(self):
        self.assertIs(watch.lead_relay.github.comment_time, github.comment_time)


if __name__ == "__main__":
    unittest.main()
