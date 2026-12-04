"""全貌总览里多一节「欠 Owner 的答复」（#42）：`ledger.py` 只读文件，不写任何文件。

验收第四条：`ledger.py` 的输出里有 `欠 Owner 的答复：` 一节，列出冷读过还没发的草稿，位置在「主干」之后、「待答的题：」之前；
跑完后协作目录里所有文件的内容和修改时间都没变。
验收第五条：答复发出去以后，这一节不再列它。验收第八条：会话记录不存在、会话号取不到时照常运行，欠账照列。
不变式：`ledger.py` 不写任何文件；原有各节的内容和先后不变。

夹具和注入方式见 `tests/lead/test_lead_owed.py` 的文件头。子进程的时区定在 UTC，所以冷读时间里的时分看得准。
标着「保持」的断言今天就是通过的；其余的今天不通过，等实现。
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.lead import test_lead_owed as kit  # noqa: E402

T0 = kit.T0
minutes = kit.minutes

OWED_TITLE = "欠 Owner 的答复："
MAIN_LINE = "主干：正常"
QUESTIONS_TITLE = "待答的题："


def original_overview(coord):
    """今天的 `ledger.py` 对这份夹具（两条决定、两行手记，别的都空）打印的全部行，逐字。"""
    return [
        f"协作目录：{coord}",
        "在跑：无",
        "计划：没有闸记录，先跑 ticket-gate.py",
        MAIN_LINE,
        QUESTIONS_TITLE,
        "无",
        "未完成的交办：",
        "无",
        "最近的决定：",
        *kit.DECISIONS_TEXT.splitlines(),
        "领队手记：",
        *kit.HANDOFF_TEXT.splitlines(),
        "待做的合入后确认：",
        "无",
    ]


class LedgerOwedTest(kit.OwedCase):
    def setUp(self):
        super().setUp()
        (self.coord / "decisions.md").write_text(kit.DECISIONS_TEXT, encoding="utf-8")
        (self.coord / "HANDOFF.md").write_text(kit.HANDOFF_TEXT, encoding="utf-8")
        self.seat(kit.SESSION_A)

    def owed_section(self, lines):
        """把总览拆成（这一节的条目, 去掉这一节以后剩下的行）；这一节必须紧跟「主干」、后面紧接「待答的题：」。"""
        self.assertIn(OWED_TITLE, lines, "总览里要有「欠 Owner 的答复：」一节")
        start = lines.index(OWED_TITLE)
        self.assertEqual(lines[start - 1], MAIN_LINE, "「欠 Owner 的答复：」一节要紧跟在「主干」那一行之后")
        self.assertIn(QUESTIONS_TITLE, lines[start:], "「欠 Owner 的答复：」一节要在「待答的题：」之前")
        end = lines.index(QUESTIONS_TITLE, start)
        return lines[start + 1:end], lines[:start] + lines[end:]

    def test_ledger_help_exits_zero(self):
        """子进程跑 `ledger.py --help` 能正常加载兄弟脚本并退出 0。"""
        result = self.script("ledger.py", "--help")
        self.assertEqual(result.returncode, 0, f"`ledger.py --help` 应当退出 0{self.shown(result)}")

    def test_owed_section_sits_between_main_branch_and_open_questions(self):
        """验收：这一节列出每份欠着的草稿（文件名和冷读时间），位置在「主干」之后、「待答的题：」之前；别的节原样；不写文件。"""
        self.two_owed()
        before = self.tree(self.coord)

        lines = self.ledger(T0 + minutes(12))
        with self.subTest("协作目录里的文件没变（保持）"):
            self.assertEqual(self.tree(self.coord), before)

        items, rest = self.owed_section(lines)
        self.assertEqual(len(items), 2, f"两份欠着的草稿，每份一行：{items}")
        borrow = [item for item in items if kit.BORROW_NAME in item]
        limit = [item for item in items if kit.LIMIT_NAME in item]
        self.assertEqual((len(borrow), len(limit)), (1, 1), f"每份草稿的文件名各在一行里：{items}")
        self.assertIn("09:00", borrow[0], "借书页那份是 09:00 冷读的，这一行要带冷读时间")
        self.assertIn("09:07", limit[0], "借书上限那份是 09:07 冷读的，这一行要带冷读时间")
        self.assertEqual(rest, original_overview(self.coord), "原有各节的内容和先后不许变")

    def test_empty_owed_section_reads_like_the_other_empty_sections(self):
        """「要做的事」第 4 条：没有欠的时候，照其他各节的空节写法——标题下面一行「无」。"""
        with self.subTest("还没有 owed-replies.json"):
            before = self.tree(self.coord)
            items, rest = self.owed_section(self.ledger(T0))
            self.assertEqual(items, ["无"])
            self.assertEqual(rest, original_overview(self.coord), "原有各节的内容和先后不许变")
            self.assertEqual(self.tree(self.coord), before, "`ledger.py` 不许写文件，也不许新建 owed-replies.json")

        with self.subTest("记过的都销了账"):
            borrow = self.draft(kit.BORROW_NAME, kit.BORROW_TEXT)
            self.cold_read(borrow, T0)
            done = self.owed("sent", borrow, now=T0 + minutes(5))
            self.assertEqual(done.returncode, 0, f"`owed.py sent` 应当成功{self.shown(done)}")
            items, _rest = self.owed_section(self.ledger(T0 + minutes(6)))
            self.assertEqual(items, ["无"])

    def test_sent_reply_is_no_longer_listed_and_nothing_is_written(self):
        """验收：记下之后会话记录里有了那条助手消息，这一节不再列它；`ledger.py` 这时也不写文件（销账留给别的命令）。"""
        borrow = self.draft(kit.BORROW_NAME, kit.BORROW_TEXT)
        self.cold_read(borrow, T0)
        asked = kit.before_cold_read(borrow, kit.BORROW_TEXT)
        self.transcript(kit.SESSION_A, asked)
        items, _rest = self.owed_section(self.ledger(T0 + minutes(3)))
        self.assertEqual(len(items), 1, f"还没发出去的时候要列：{items}")
        self.assertIn(kit.BORROW_NAME, items[0])

        self.transcript(kit.SESSION_A, [*asked, kit.lead_says(T0 + minutes(4), kit.text(kit.BORROW_TEXT))])
        before = self.tree(self.coord)
        items, rest = self.owed_section(self.ledger(T0 + minutes(5)))
        self.assertEqual(items, ["无"], "答复已经发出去了，这一节不该再列它")
        self.assertEqual(rest, original_overview(self.coord), "原有各节的内容和先后不许变")
        self.assertEqual(self.tree(self.coord), before, "判断出已经发出去了，`ledger.py` 也不许改协作目录里的文件")

        with self.subTest("之后叫醒也不再报"):
            self.assertEqual(kit.owed_lines(self.wake(T0 + minutes(6))), [])

    def test_still_listed_when_session_or_transcript_is_missing(self):
        """验收：会话号取不到、会话记录不存在时，`ledger.py` 照常运行，欠账照列。"""
        borrow = self.draft(kit.BORROW_NAME, kit.BORROW_TEXT)
        self.cold_read(borrow, T0)
        self.assertFalse(self.config.exists(), "夹具：这时 Claude 配置目录还不存在")

        with self.subTest("会话号有、会话记录不存在"):
            items, rest = self.owed_section(self.ledger(T0 + minutes(3)))
            self.assertEqual(len(items), 1, f"照列：{items}")
            self.assertIn(kit.BORROW_NAME, items[0])
            self.assertEqual(rest, original_overview(self.coord), "原有各节的内容和先后不许变")

        with self.subTest("herdr 问不到，seat.json 里也没有会话号"):
            self.herdr(None, down=True)
            self.seat(None)
            limit = self.draft(kit.LIMIT_NAME, kit.LIMIT_TEXT)
            self.cold_read(limit, T0 + minutes(7), pane=None)
            items, _rest = self.owed_section(self.ledger(T0 + minutes(12)))
            self.assertEqual(len(items), 2, f"两份都照列：{items}")
            self.assertEqual(sorted(name for name in (kit.BORROW_NAME, kit.LIMIT_NAME)
                                    if any(name in item for item in items)),
                             sorted([kit.BORROW_NAME, kit.LIMIT_NAME]))


if __name__ == "__main__":
    unittest.main()
