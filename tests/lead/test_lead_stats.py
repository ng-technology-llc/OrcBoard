"""测试写坏了记下原因并统计（#45）：`stats.py` 的第 6 类、`record-test-defect`、`report` 的「测试问题」一节、
`close-test-cause`，以及评审打回分类从五类改成六类的说法。

统计脚本全部按命令行真跑（`python3 stats.py …`），`LEAD_STATE_DIR` 指到每条用例自己的临时目录，不读写本机
真实统计（`stats.py:17-20`）。不打桩：被测的就是脚本读写 `review-stats.jsonl` 和打出的报告。

`record-test-defect` 的参数由这组测试定下（工单只写了要记哪几样）：
    stats.py record-test-defect --project <项目> --issue <单号> --test-file <测试文件路径> \
        --type <漏报|误报|不稳> --cause <第N条|没管到>
`close-test-cause` 的参数照工单原样：`--cause`、`--how 自动检查|改规矩`、`--what`、`--why-not-check`。

标着「保持」的子用例今天就通过；其余今天不通过，等实现。
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATS = ROOT / "skills" / "lead" / "scripts" / "stats.py"

PROJECT = "orc"
TEST_RULE = "test-rule:"
TEST_RULE_TAIL = "先看能不能做成自动检查，做不成再改规矩和写测试的任务书"


def issue_mentioned(text, number):
    """这一行里出现了单号 number（前后不是数字）。"""
    return re.search(rf"(?<!\d){number}(?!\d)", text) is not None


class StatsCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-stats-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.state = self.tmp / "state"
        self.env = {key: value for key, value in os.environ.items()
                    if not key.startswith("LEAD_") and not key.startswith("HERDR_")}
        self.env["LEAD_STATE_DIR"] = str(self.state)
        # 脚本在临时目录里跑，不往被测检出写东西。
        self.cwd = self.tmp / "cwd"
        self.cwd.mkdir()

    @property
    def stats_file(self):
        return self.state / "review-stats.jsonl"

    def run_stats(self, *args):
        return subprocess.run([sys.executable, str(STATS), *[str(a) for a in args]],
                              cwd=self.cwd, env=self.env, capture_output=True, text=True, timeout=60)

    def ok(self, *args):
        done = self.run_stats(*args)
        self.assertEqual(done.returncode, 0, f"stats.py {' '.join(map(str, args))} 失败：{done.stderr}")
        return done

    def records(self):
        if not self.stats_file.is_file():
            return []
        return [json.loads(line) for line in self.stats_file.read_text(encoding="utf-8").splitlines() if line.strip()]

    def review(self, issue, round_num, verdict, cats=None, model="model-a", reviewer="model-r"):
        args = ["record", "--project", PROJECT, "--issue", issue, "--round", round_num, "--verdict", verdict,
                "--impl-agent", "agent-a", "--impl-account", "1", "--impl-model", model,
                "--review-model", reviewer, "--risk", "normal"]
        if cats:
            args += ["--fail-categories", cats]
        self.ok(*args)

    def defect(self, issue, path, kind, cause):
        self.ok("record-test-defect", "--project", PROJECT, "--issue", issue,
                "--test-file", path, "--type", kind, "--cause", cause)

    def report(self):
        return self.ok("report").stdout

    def rule_lines(self, report):
        return [line for line in report.splitlines() if line.startswith(TEST_RULE)]


class SixthCategoryTest(StatsCase):
    def test_category_six_shows_in_fail_distribution_and_header(self):
        """验收：`record --fail-categories 6` 之后，`report` 的分布里出现 `6: 1`，表头是「1–6」。"""
        self.review(101, 1, "FAIL", cats="6")
        self.review(101, 2, "PASS")
        out = self.report()
        self.assertIn("FAIL 类别分布 1–6 与未标", out)
        self.assertNotIn("1–5", out)
        rows = [line for line in out.splitlines() if line.startswith("| model-r ")]
        self.assertEqual(len(rows), 1, out)
        self.assertRegex(rows[0], r"\|\s*6: 1\s*\|\s*$")

    def test_categories_one_to_five_are_counted_as_before(self):
        """不变式（保持）：1 到 5 类的统计结果不变；6 和它们并列。"""
        cases = (
            ("只有 1 到 5（保持）", (("1,5", 201), ("3", 202)), "1: 1, 3: 1, 5: 1"),
            ("2 和 6 并列", (("2,6", 203), ("6", 204)), "2: 1, 6: 2"),
        )
        for name, fails, expected in cases:
            with self.subTest(情形=name):
                self.setUp()
                for cats, issue in fails:
                    self.review(issue, 1, "FAIL", cats=cats)
                    self.review(issue, 2, "PASS")
                out = self.report()
                rows = [line for line in out.splitlines() if line.startswith("| model-r ")]
                self.assertEqual(len(rows), 1, out)
                self.assertRegex(rows[0], rf"\|\s*{re.escape(expected)}\s*\|\s*$")


class TestDefectReportTest(StatsCase):
    def test_section_lists_cause_count_and_issues(self):
        """要做的事 4：`report` 加一节「测试问题」，按原因计数并列出单号。只有一条时也列出来，但不打 test-rule 行。"""
        self.defect(31, "tests/test_board_rows.py", "漏报", "第7条")
        self.defect(32, "tests/test_wake_poll.py", "不稳", "没管到")
        out = self.report()
        lines = out.splitlines()
        self.assertTrue(any(line.strip().strip("#").strip() == "测试问题" or line.startswith("测试问题")
                            for line in lines), f"要有「测试问题」一节：\n{out}")
        start = next(i for i, line in enumerate(lines) if "测试问题" in line)
        section = lines[start:]
        seventh = [line for line in section if "第7条" in line and not line.startswith(TEST_RULE)]
        unruled = [line for line in section if "没管到" in line and not line.startswith(TEST_RULE)]
        self.assertTrue(seventh and issue_mentioned(seventh[0], 31) and issue_mentioned(seventh[0], 1),
                        f"第7条 那一行要有次数 1 和单号 31：\n{out}")
        self.assertTrue(unruled and issue_mentioned(unruled[0], 32), f"没管到 那一行要有单号 32：\n{out}")
        self.assertEqual(self.rule_lines(out), [])

    def test_rule_line_appears_from_the_second_time(self):
        """验收：同一原因两条时打出 `test-rule:` 行；只有一条时不打（两个不同原因各一条也不打）。"""
        with self.subTest(情形="一条"):
            self.defect(41, "tests/test_board_rows.py", "漏报", "第4条")
            self.assertEqual(self.rule_lines(self.report()), [])
        with self.subTest(情形="两个原因各一条"):
            self.defect(42, "tests/test_wake_poll.py", "误报", "第7条")
            self.assertEqual(self.rule_lines(self.report()), [])
        with self.subTest(情形="同一原因两条"):
            self.defect(43, "tests/test_relay_merge.py", "不稳", "第4条")
            rules = self.rule_lines(self.report())
            self.assertEqual(len(rules), 1, rules)
            self.assertTrue(rules[0].startswith("test-rule: 第4条 已出现 2 次（"), rules[0])
            self.assertTrue(rules[0].endswith(TEST_RULE_TAIL), rules[0])
            self.assertTrue(issue_mentioned(rules[0], 41) and issue_mentioned(rules[0], 43), rules[0])
            self.assertFalse(issue_mentioned(rules[0], 42), rules[0])

    def test_unruled_cause_also_counts(self):
        """「没管到」也是一种原因：第二次起一样打 test-rule 行。"""
        self.defect(51, "tests/test_board_rows.py", "误报", "没管到")
        self.defect(52, "tests/test_wake_poll.py", "漏报", "没管到")
        rules = self.rule_lines(self.report())
        self.assertEqual(len(rules), 1, rules)
        self.assertTrue(rules[0].startswith("test-rule: 没管到 已出现 2 次（"), rules[0])

    def test_closed_cause_counts_only_newer_records(self):
        """验收：`close-test-cause` 之后不再打；关闭后又来两条，再打，且只数关闭之后的。"""
        self.defect(61, "tests/test_board_rows.py", "漏报", "第4条")
        self.defect(62, "tests/test_wake_poll.py", "不稳", "第4条")
        self.assertEqual(len(self.rule_lines(self.report())), 1)

        self.ok("close-test-cause", "--cause", "第4条", "--how", "自动检查", "--what", "check_sleep_in_tests")
        closed = [r for r in self.records() if r.get("kind") == "test-cause-closed"]
        self.assertEqual(len(closed), 1, self.records())
        self.assertEqual(self.rule_lines(self.report()), [])

        self.defect(63, "tests/test_relay_merge.py", "漏报", "第4条")
        self.assertEqual(self.rule_lines(self.report()), [], "关闭后只来一条，不打")
        self.defect(64, "tests/test_stats_week.py", "误报", "第4条")
        rules = self.rule_lines(self.report())
        self.assertEqual(len(rules), 1, rules)
        self.assertTrue(rules[0].startswith("test-rule: 第4条 已出现 2 次（"), rules[0])
        self.assertTrue(issue_mentioned(rules[0], 63) and issue_mentioned(rules[0], 64), rules[0])
        for old in (61, 62):
            self.assertFalse(issue_mentioned(rules[0], old), rules[0])

    def test_close_only_touches_its_own_cause(self):
        """关闭一个原因，别的原因照旧打。"""
        for issue, cause in ((71, "第4条"), (72, "第4条"), (73, "第7条"), (74, "第7条")):
            self.defect(issue, "tests/test_board_rows.py", "漏报", cause)
        self.ok("close-test-cause", "--cause", "第4条", "--how", "改规矩", "--what", "第4条补一句",
                "--why-not-check", "失败原因要人看日志才分得清")
        rules = self.rule_lines(self.report())
        self.assertEqual(len(rules), 1, rules)
        self.assertTrue(rules[0].startswith("test-rule: 第7条 已出现 2 次（"), rules[0])

    def test_rule_change_without_reason_is_refused(self):
        """验收：`close-test-cause --how 改规矩` 不带 `--why-not-check`：退出码 2，不写记录。"""
        self.defect(81, "tests/test_board_rows.py", "漏报", "第4条")
        self.defect(82, "tests/test_wake_poll.py", "不稳", "第4条")
        before = self.stats_file.read_bytes()
        done = self.run_stats("close-test-cause", "--cause", "第4条", "--how", "改规矩", "--what", "第4条补一句")
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(self.stats_file.read_bytes(), before, "被拒时不许写记录")
        self.assertEqual(len(self.rule_lines(self.report())), 1, "没关上，test-rule 行照旧")


class ReviewNumbersUnchangedTest(StatsCase):
    def test_defect_and_closed_records_leave_review_numbers_alone(self):
        """验收：`test-defect` 和 `test-cause-closed` 记录不改变首过率、平均轮数、FAIL 分布。"""
        self.review(91, 1, "PASS")
        self.review(92, 1, "FAIL", cats="2")
        self.review(92, 2, "PASS")

        def table_rows(out):
            return [line for line in out.splitlines()
                    if line.startswith("| model-a ") or line.startswith("| model-r ")]

        before = table_rows(self.report())
        # 预先算好的字面值：2 张单、首轮 PASS 1 张、50.0%、平均 1.50 轮、FAIL 分布 2: 1。
        self.assertEqual(len(before), 2, before)
        for row in before:
            self.assertRegex(row, r"\|\s*2\s*\|\s*1\s*\|\s*50\.0%\s*\|\s*1\.50\s*\|")
        self.assertRegex(before[1], r"\|\s*2: 1\s*\|\s*$")

        self.defect(91, "tests/test_board_rows.py", "漏报", "第4条")
        self.defect(92, "tests/test_wake_poll.py", "不稳", "第4条")
        self.ok("close-test-cause", "--cause", "第4条", "--how", "自动检查", "--what", "check_sleep_in_tests")
        self.defect(93, "tests/test_relay_merge.py", "误报", "第1条")
        kinds = sorted(r.get("kind", "") for r in self.records())
        self.assertEqual(kinds, ["", "", "", "test-cause-closed", "test-defect", "test-defect", "test-defect"])
        self.assertEqual(table_rows(self.report()), before)


class WordingTest(unittest.TestCase):
    """评审打回分类改成六类的说法（查检出里的文件本身，用本机真的 git）。"""

    def read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_five_category_wording_is_gone(self):
        """验收：`git grep -n -i '五类\\|five categor\\|five allowed\\|1–5' -- skills/lead` 只剩 PLAN.md:57。"""
        done = subprocess.run(
            ["git", "grep", "-n", "-i", r"五类\|five categor\|five allowed\|1–5", "--", "skills/lead"],
            cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertIn(done.returncode, (0, 1), done.stderr)
        hits = [line.split(":", 2) for line in done.stdout.splitlines()]
        # 工单点名的每一处各一个用例：(文件, 那一处原来的说法里独有的一段)。改完后这些文件里都不许再命中。
        sites = (
            ("skills/lead/briefs/review.md", "introduce any of the five categories"),  # :65
            ("skills/lead/briefs/review.md", "strictly by the five categories below"),  # :75
            ("skills/lead/briefs/review.md", "state which of the following five categories"),  # :77
            ("skills/lead/briefs/review.md", "cannot cite one of the above five categories"),  # :84
            ("skills/lead/briefs/review.md", "cited from the five allowed categories"),  # :194
            ("skills/lead/DELIVERY.md", "strictly by the five allowed categories"),  # :95
            ("skills/lead/scripts/stats.py", "FAIL 类别分布 1–5"),  # :823
        )
        for path, phrase in sites:
            with self.subTest(位置=path, 说法=phrase):
                self.assertEqual([hit for hit in hits if hit[0] == path and phrase in hit[2]], [])
        self.assertEqual([":".join(hit[:2]) for hit in hits], ["skills/lead/PLAN.md:57"], done.stdout)

    def test_review_brief_has_category_six(self):
        """要做的事 3：`review.md` 加第 6 类「测试没卡到」；第 5 类（泄露或丢数据）例外的那半句不变（保持）。"""
        text = self.read("skills/lead/briefs/review.md")
        lines = [line for line in text.splitlines() if line.strip()]
        # review.md 里还有别的编号清单也有「6.」，所以认紧跟在第 5 类（Leak or loss）后面的那一行。
        fifth = [i for i, line in enumerate(lines) if line.startswith("5. Leak or loss")]
        self.assertEqual(len(fifth), 1, "第 5 类那一行要保持原样（保持）")
        sixth = lines[fifth[0] + 1] if fifth[0] + 1 < len(lines) else ""
        self.assertTrue(sixth.startswith("6."), f"第 5 类后面要接着第 6 类：{sixth!r}")
        self.assertIn("测试没卡到", sixth)
        self.assertIn("except for Category 5 (leak or data loss)", text)
        self.assertIn("第 5 类（泄露/丢数据）除外", text)
        self.assertIn("N is 1–6", text)

    def test_defect_line_format_is_in_briefs_and_rules(self):
        """要做的事 1：`测试问题：` 一行的格式写进三份任务书和 `TEST-RULES.md`。"""
        line = "测试问题：<测试文件路径> <漏报|误报|不稳> <第N条|没管到>"
        for rel in ("skills/lead/briefs/implement.md", "skills/lead/briefs/fixer.md",
                    "skills/lead/briefs/test-writer.md", "skills/lead/TEST-RULES.md"):
            with self.subTest(文件=rel):
                self.assertIn(line, self.read(rel))

    def test_weekly_report_step_mentions_test_rule(self):
        """要做的事 4：`WAKE.md` 每周发报告那一步，有 `test-rule:` 行就按 `TEST-RULES.md`「怎么改这份规矩」处理。"""
        text = self.read("skills/lead/WAKE.md")
        start = text.index("## 5. Weekly review report")
        end = text.index("\n## ", start + 1)
        section = text[start:end]
        self.assertIn("test-rule:", section)
        self.assertIn("TEST-RULES.md", section)
        self.assertIn("怎么改这份规矩", section)


if __name__ == "__main__":
    unittest.main()
