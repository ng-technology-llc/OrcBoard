"""冷读通过的草稿记为待发（#42）：`coldread.py --file` 记账，打印的文字和退出码不变。

验收第一条：`coldread.py --file <草稿>` 得到 `coldread: ok` 后，`owed.py list` 有这一条；同一份草稿有提醒时不记；
从标准输入读的不记。不变式：冷读的退出码恒为 0，打印的检查结果和改动前逐字相同；记录写不进去只往标准错误打一行。

夹具和注入方式见 `tests/lead/test_lead_owed.py` 的文件头：脚本在临时仓库里跑，时间经 `LEAD_OWED_NOW` 注入。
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


class ColdReadRecordTest(kit.OwedCase):
    def test_clean_draft_read_from_a_file_is_recorded(self):
        """验收：`--file` 的草稿冷读通过，`owed.py list` 立刻有这一条；打印和退出码照旧。"""
        borrow = self.draft(kit.BORROW_NAME, kit.BORROW_TEXT)
        limit = self.draft(kit.LIMIT_NAME, kit.LIMIT_TEXT)

        first = self.script("coldread.py", "--file", borrow, now=T0)
        with self.subTest("打印和退出码（保持）"):
            self.assertEqual((first.returncode, first.stdout, first.stderr), (0, "coldread: ok\n", ""))
        listed = self.listed(T0)
        self.assertIn(kit.BORROW_NAME, listed, "冷读通过的草稿要记下来，`owed.py list` 里要有它")
        self.assertNotIn(kit.LIMIT_NAME, listed, "还没冷读的草稿不在 `owed.py list` 里")

        second = self.script("coldread.py", "--file", limit, now=T0 + minutes(7))
        self.assertEqual((second.returncode, second.stdout, second.stderr), (0, "coldread: ok\n", ""))
        listed = self.listed(T0 + minutes(7))
        self.assertIn(kit.BORROW_NAME, listed, "先记下的那份还在")
        self.assertIn(kit.LIMIT_NAME, listed, "第二份冷读通过后也要记下来")

    def test_draft_with_reminders_is_not_recorded(self):
        """验收：冷读有提醒的草稿不记；它打印的提醒逐字照旧。"""
        borrow = self.draft(kit.BORROW_NAME, kit.BORROW_TEXT)
        reminder = self.draft(kit.REMINDER_NAME, kit.REMINDER_TEXT)
        self.cold_read(borrow, T0)

        result = self.script("coldread.py", "--file", reminder, now=T0 + minutes(1))
        with self.subTest("打印和退出码（保持）"):
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, kit.REMINDER_OUTPUT, ""))

        listed = self.listed(T0 + minutes(2))
        self.assertIn(kit.BORROW_NAME, listed, "冷读通过的那份要记下来")
        self.assertNotIn(kit.REMINDER_NAME, listed, "有提醒的草稿不记")
        self.assertEqual(kit.owed_lines(self.wake(T0 + minutes(10))), [kit.owed_line(kit.BORROW_NAME, 10)],
                         "`wake.py` 只报冷读通过的那一份")

    def test_draft_read_from_standard_input_is_not_recorded(self):
        """验收：从标准输入读的草稿不记，冷读通过也不记；协作目录里的文件一个都不变。"""
        borrow = self.draft(kit.BORROW_NAME, kit.BORROW_TEXT)
        self.cold_read(borrow, T0)
        self.assertIn(kit.BORROW_NAME, self.listed(T0), "用 `--file` 冷读通过的那份要记下来")

        before = self.tree(self.coord)
        clean = self.script("coldread.py", now=T0 + minutes(1), stdin=kit.LIMIT_TEXT)
        noisy = self.script("coldread.py", now=T0 + minutes(1), stdin=kit.REMINDER_TEXT)
        with self.subTest("打印和退出码（保持）"):
            self.assertEqual((clean.returncode, clean.stdout, clean.stderr), (0, "coldread: ok\n", ""))
            self.assertEqual((noisy.returncode, noisy.stdout, noisy.stderr), (0, kit.REMINDER_OUTPUT, ""))
        self.assertEqual(self.tree(self.coord), before, "从标准输入读草稿时，协作目录里的文件不该有任何变化")
        self.assertEqual(kit.owed_lines(self.wake(T0 + minutes(10))), [kit.owed_line(kit.BORROW_NAME, 10)],
                         "`wake.py` 只报用 `--file` 冷读通过的那一份")

    def test_cold_reading_the_same_path_again_replaces_the_record(self):
        """「要做的事」第 2 条：同一路径再冷读一次，盖掉旧记录。只欠一条，时间从后一次算。"""
        borrow = self.draft(kit.BORROW_NAME, kit.BORROW_TEXT)
        self.cold_read(borrow, T0)
        self.cold_read(borrow, T0 + minutes(7))
        self.assertEqual(kit.owed_lines(self.wake(T0 + minutes(10))), [kit.owed_line(kit.BORROW_NAME, 3)],
                         "同一份草稿冷读两次只欠一条，分钟数从后一次冷读算")

    def test_record_that_cannot_be_written_costs_one_stderr_line_only(self):
        """不变式：记录写不进去时，冷读照旧打印、照旧退出 0，只往标准错误打一行。"""
        borrow = self.draft(kit.BORROW_NAME, kit.BORROW_TEXT)
        reminder = self.draft(kit.REMINDER_NAME, kit.REMINDER_TEXT)
        # 记录文件的位置被一个目录占着：读不了，也换不进去。
        (self.coord / kit.OWED_FILE).mkdir()

        result = self.script("coldread.py", "--file", borrow, now=T0)
        self.assertEqual((result.returncode, result.stdout), (0, "coldread: ok\n"),
                         f"记录写不进去也不改冷读的打印和退出码{self.shown(result)}")
        self.assertNotIn("Traceback", result.stderr, f"记录写不进去不该崩{self.shown(result)}")
        self.assertEqual(len(result.stderr.splitlines()), 1,
                         f"记录写不进去时，标准错误只打一行{self.shown(result)}")

        with self.subTest("有提醒的草稿：打印和退出码（保持）"):
            noisy = self.script("coldread.py", "--file", reminder, now=T0)
            self.assertEqual((noisy.returncode, noisy.stdout), (0, kit.REMINDER_OUTPUT))
        with self.subTest("读不到的草稿：打印和退出码（保持）"):
            missing = self.script("coldread.py", "--file", self.replies / "no-such-reply.md", now=T0)
            self.assertEqual((missing.returncode, missing.stdout), (0, ""))
            self.assertTrue(missing.stderr.startswith("coldread: 无法读取草稿："), self.shown(missing))
            self.assertEqual(len(missing.stderr.splitlines()), 1, self.shown(missing))

    def test_hc_pane_ids_are_flagged_while_words_are_allowed_across_pane_regexes(self):
        """`t7`/`t1b`/`t1v`/`t1q` 报生窗格号；`tab`/`tea`/`tee`/`test` 与带数字尾词不受误伤。"""
        scripts_dir = str(ROOT / "skills" / "lead" / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import coldread as coldread_mod
        import requests as requests_mod
        from domain import catchup as catchup_mod

        for raw in ("t7", "t1b", "t1v", "t1q", "w1:p2"):
            with self.subTest(pane=raw):
                self.assertRegex(f"去 {raw} 查看进度", coldread_mod.PANE_REF_RE)
                self.assertRegex(f"去 {raw} 查看进度", requests_mod.PANE_REF)
                self.assertRegex(f"去 {raw} 查看进度", catchup_mod._PANE_REF)
                draft = self.draft(f"pane-{raw}.md", f"已完成，细节见 {raw} 屏幕。\n")
                out = self.script("coldread.py", "--file", draft, now=T0)
                self.assertIn(raw, out.stdout)

        for word in ("tab", "tea", "tee", "test"):
            with self.subTest(word=word):
                self.assertIsNone(coldread_mod.PANE_REF_RE.search(f"open {word} view"))
                self.assertIsNone(requests_mod.PANE_REF.search(f"open {word} view"))
                self.assertIsNone(catchup_mod._PANE_REF.search(f"open {word} view"))

    def test_short_alphanumeric_words_are_not_flagged_while_pane_ids_stay_blocked(self):
        """`test1`/`tls1`/`task1`/`tab2` 不误报；`t1`/`t7`/`t1b`/`t31`/`w1:p1` 仍命中拦截。"""
        scripts_dir = str(ROOT / "skills" / "lead" / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import coldread as coldread_mod
        import requests as requests_mod
        from domain import catchup as catchup_mod

        for word in ("test1", "tls1", "task1", "tab2"):
            with self.subTest(allowed=word):
                self.assertIsNone(coldread_mod.PANE_REF_RE.search(f"修复 {word} 问题"))
                self.assertIsNone(requests_mod.PANE_REF.search(f"修复 {word} 问题"))
                self.assertIsNone(catchup_mod._PANE_REF.search(f"修复 {word} 问题"))

        self.assertIsNone(requests_mod.text_problem("修复 test1 与 tls1"))

        for raw in ("t1", "t7", "t1b", "t31", "w1:p1"):
            with self.subTest(flagged=raw):
                self.assertRegex(f"去 {raw} 查看进度", coldread_mod.PANE_REF_RE)
                self.assertRegex(f"去 {raw} 查看进度", requests_mod.PANE_REF)
                self.assertRegex(f"去 {raw} 查看进度", catchup_mod._PANE_REF)
                self.assertIsNotNone(requests_mod.text_problem(f"去 {raw} 查看进度"))


if __name__ == "__main__":
    unittest.main()
