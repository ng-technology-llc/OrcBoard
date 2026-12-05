"""叫醒时把冷读过还没发的答复报在最前面（#42）：`wake.py` 的 `owed:` 行。

验收第二条：记下不到 2 分钟时 `wake.py` 不打 `owed:`；超过 2 分钟，输出的第一行是 `owed:` 并点名这份草稿。
验收第五条：会话记录里，记下之后有一条助手消息的正文文字块含草稿开头，下一次 `wake.py` 不再报这条。
验收第六条：草稿开头只出现在工具调用的入参里，或只出现在用户消息里，都不销账。
验收第八条：会话记录不存在、会话号取不到时，`wake.py` 照常运行，欠账照报。

夹具和注入方式见 `tests/lead/test_lead_owed.py` 的文件头。这里跑的是真的 `wake.py` 整条：临时仓库没有 origin，
`gh` 是假的，所以别的几段只会打几行 `error:`，第一段（ticket-gate）必有一行，看得出 `owed:` 排在它前面。
标着「保持」的断言今天就是通过的；其余的今天不通过，等实现。
"""

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.lead import test_lead_owed as kit  # noqa: E402

T0 = kit.T0
minutes = kit.minutes


class WakeOwedTest(kit.OwedCase):
    def recorded(self):
        """借书页那份草稿在 T0 冷读通过；领队的会话是 SESSION_A，seat.json 记的也是它。"""
        self.seat(kit.SESSION_A)
        borrow = self.draft(kit.BORROW_NAME, kit.BORROW_TEXT)
        self.cold_read(borrow, T0)
        return borrow

    def test_owed_line_is_first_once_two_minutes_have_passed(self):
        """验收：不到 2 分钟不报；超过 2 分钟，第一行是 `owed:`，点名草稿文件名和过了几分钟；别的行原样跟在后面。"""
        self.recorded()

        early = self.wake(T0 + minutes(1))
        with self.subTest("不到 2 分钟不报（保持）"):
            self.assertEqual(kit.owed_lines(early), [])
        # 夹具自查：第一段 ticket-gate 在这个临时仓库里必有一行，这样才看得出 owed 排在第一段前面。
        self.assertTrue(early and early[0].startswith("error: ticket-gate"),
                        f"夹具变了：wake.py 第一段在临时仓库里应当有一行 error: ticket-gate，实际：{early}")

        late = self.wake(T0 + minutes(3))
        self.assertEqual(late[:1], [kit.owed_line(kit.BORROW_NAME, 3)],
                         "记下超过 2 分钟还没发，`wake.py` 的第一行要是这份草稿的 owed 行")
        self.assertEqual(late[1:], early, "`owed:` 行排在最前面，别的行原样跟在后面")

    def test_every_overdue_draft_gets_its_own_line(self):
        """「要做的事」第 4 条：超过 2 分钟的每一条各一行，都排在别的行前面；不到 2 分钟的那条先不报。"""
        self.seat(kit.SESSION_A)
        self.two_owed()

        one = self.wake(T0 + minutes(8))
        self.assertEqual(kit.owed_lines(one), [kit.owed_line(kit.BORROW_NAME, 8)],
                         "借书页那份过了 8 分钟要报；借书上限那份才 1 分钟，先不报")
        self.assertEqual(one[:1], [kit.owed_line(kit.BORROW_NAME, 8)])

        both = self.wake(T0 + minutes(12))
        expected = sorted([kit.owed_line(kit.BORROW_NAME, 12), kit.owed_line(kit.LIMIT_NAME, 5)])
        self.assertEqual(sorted(both[:2]), expected, "两份都超过 2 分钟：各一行，都排在最前面")
        self.assertEqual(len(kit.owed_lines(both)), 2, "每份草稿只报一行")

    def test_reply_sent_after_the_cold_read_is_not_reported_again(self):
        """验收：记下之后会话记录里多了一条助手消息、正文含草稿开头，下一次 `wake.py` 不再报这条。"""
        borrow = self.recorded()
        asked = kit.before_cold_read(borrow, kit.BORROW_TEXT)
        self.transcript(kit.SESSION_A, asked)
        self.assertEqual(kit.owed_lines(self.wake(T0 + minutes(3))), [kit.owed_line(kit.BORROW_NAME, 3)],
                         "还没发出去的时候要报")

        self.transcript(kit.SESSION_A, [*asked, kit.lead_says(T0 + minutes(4), kit.text(kit.BORROW_TEXT))])
        self.assertEqual(kit.owed_lines(self.wake(T0 + minutes(5))), [], "答复已经发出去了，不该再报")
        self.assertNotIn(kit.BORROW_NAME, self.listed(T0 + minutes(5)), "发出去的那份不该还在 `owed.py list` 里")
        self.assertEqual(kit.owed_lines(self.wake(T0 + minutes(30))), [], "销掉的账不会再回来")

    def test_reply_text_split_differently_still_counts_as_sent(self):
        """比对用的是规整后的开头（去空白和 Markdown 记号）：发出去的话字没变，只是换了行、加了粗，也算发出。"""
        borrow = self.recorded()
        self.assertEqual(kit.owed_lines(self.wake(T0 + minutes(3))), [kit.owed_line(kit.BORROW_NAME, 3)],
                         "还没发出去的时候要报")

        said = ("**借书页空白的问题已经修好，**\n今天下午 合入了主分支。\n"
                "还书提醒还在等另一个人复核，\n明天上午十点前给您结果。")
        self.transcript(kit.SESSION_A, [*kit.before_cold_read(borrow, kit.BORROW_TEXT),
                                        kit.lead_says(T0 + minutes(4), kit.text(said))])
        self.assertEqual(kit.owed_lines(self.wake(T0 + minutes(5))), [],
                         "发出去的话只是换了行、加了粗，规整后开头相同：算发出，不该再报")

    def test_tool_call_input_alone_does_not_settle(self):
        """验收：草稿开头只出现在助手消息的工具调用入参里（改草稿、重写草稿），不销账。"""
        borrow = self.recorded()
        rewrite = kit.tool_use("Write", file_path=str(borrow), content=kit.BORROW_TEXT)
        edit = kit.tool_use("Edit", file_path=str(borrow), old_string=kit.BORROW_TEXT.splitlines()[0],
                            new_string="借书页空白的问题已经修好，今天下午三点合入了主分支。")
        self.transcript(kit.SESSION_A, [
            *kit.before_cold_read(borrow, kit.BORROW_TEXT),
            kit.lead_says(T0 + minutes(1), kit.text("我把草稿里的时间再核对一遍。"), rewrite),
            kit.owner_says(T0 + minutes(1), [kit.tool_result(rewrite, f"The file {borrow} has been updated.")]),
            kit.lead_says(T0 + minutes(2), edit),
            kit.owner_says(T0 + minutes(2), [kit.tool_result(edit, f"The file {borrow} has been updated.")]),
        ])
        self.assertEqual(kit.owed_lines(self.wake(T0 + minutes(5))), [kit.owed_line(kit.BORROW_NAME, 5)],
                         "工具调用入参里带着草稿内容不算发出：照报")
        self.assertIn(kit.BORROW_NAME, self.listed(T0 + minutes(5)), "工具调用入参里带着草稿内容不算发出：还欠着")

    def test_owner_message_alone_does_not_settle(self):
        """验收：草稿开头只出现在用户消息里（交办人的话、压缩摘要、读文件的结果），不销账。"""
        borrow = self.recorded()
        read = kit.tool_use("Read", file_path=str(borrow))
        self.transcript(kit.SESSION_A, [
            *kit.before_cold_read(borrow, kit.BORROW_TEXT),
            kit.owner_says(T0 + minutes(1), "上一段对话的摘要：领队已答复——" + kit.BORROW_TEXT),
            kit.owner_says(T0 + minutes(2), [kit.text("你是不是想说这个：\n" + kit.BORROW_TEXT)]),
            kit.lead_says(T0 + minutes(3), kit.text("我看一下草稿现在的内容。"), read),
            kit.owner_says(T0 + minutes(3), [kit.tool_result(read, kit.BORROW_TEXT)]),
        ])
        self.assertEqual(kit.owed_lines(self.wake(T0 + minutes(5))), [kit.owed_line(kit.BORROW_NAME, 5)],
                         "只在用户消息里出现不算发出：照报")
        self.assertIn(kit.BORROW_NAME, self.listed(T0 + minutes(5)), "只在用户消息里出现不算发出：还欠着")

    def test_still_reported_when_no_session_id_can_be_read(self):
        """验收：会话号取不到（没有窗格号、herdr 问不到、seat.json 里没有会话号）时照常运行，欠账照报。"""
        self.herdr(None, down=True)
        borrow = self.draft(kit.BORROW_NAME, kit.BORROW_TEXT)
        self.cold_read(borrow, T0, pane=None)

        lines = self.wake(T0 + minutes(3), pane=None)
        self.assertEqual(lines[:1], [kit.owed_line(kit.BORROW_NAME, 3)],
                         "没有窗格号、herdr 问不到、没有 seat.json：照报")

        # 领队不是 Claude：herdr 答得上来，但没有会话号；seat.json 里也是空的。
        self.herdr(None)
        self.seat(None)
        lines = self.wake(T0 + minutes(4))
        self.assertEqual(lines[:1], [kit.owed_line(kit.BORROW_NAME, 4)], "herdr 和 seat.json 都没有会话号：照报")

    def test_still_reported_when_the_session_has_no_transcript(self):
        """验收：会话号有、会话记录不存在时照常运行，欠账照报。"""
        self.recorded()
        self.assertFalse(self.config.exists(), "夹具：这时 Claude 配置目录还不存在")
        lines = self.wake(T0 + minutes(3))
        self.assertEqual(lines[:1], [kit.owed_line(kit.BORROW_NAME, 3)], "Claude 配置目录不存在：照报")

        # 配置目录里只有别的会话的记录。
        self.transcript(kit.SESSION_B, [kit.lead_says(T0 + minutes(3), kit.text(kit.BORROW_TEXT))])
        lines = self.wake(T0 + minutes(4))
        self.assertEqual(lines[:1], [kit.owed_line(kit.BORROW_NAME, 4)],
                         "只有别的会话的记录、没有领队这个会话的：照报")


class WakeBlankWorkspaceTest(kit.OwedCase):
    """工作区环境变量全是空白时按没设处理（#208）。"""

    workspace = "   "

    def env(self, now=None, pane=""):
        return {**super().env(now, pane), "HERDR_WORKSPACE_ID": self.workspace}

    def test_blank_workspace_does_not_filter_out_workers(self):
        """另一个工作区里的同前缀工人：给了工作区 `w1` 时不算，工作区全是空白时照算。"""
        state = {"down": False, "agents": {"w2:p1": {
            "name": f"{self.PREFIX}-x9002", "pane_id": "w2:p1", "workspace_id": "w2",
            "cwd": str(self.repo), "agent": "claude"}}}
        self.herdr_state.write_text(json.dumps(state), encoding="utf-8")

        self.assertIn("watch: not running", self.wake(T0))
        self.workspace = "w1"
        self.assertNotIn("watch: not running", self.wake(T0), "夹具自查：这个工人在别的工作区")


class WakePoolResolutionTest(unittest.TestCase):
    def test_wake_pool_script_uses_multi_root_priority(self):
        import os
        import shutil
        import tempfile
        from unittest import mock

        scripts_dir = str(ROOT / "skills" / "lead" / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import wake

        tmp = Path(tempfile.mkdtemp(prefix="wake-pool-root-")).resolve()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        home = tmp / "home"
        codex_pool = home / ".codex" / "skills" / "account-pool" / "scripts" / "pool.py"
        codex_pool.parent.mkdir(parents=True)
        codex_pool.write_text("# codex\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
            os.environ.pop("LEAD_POOL_SCRIPT", None)
            os.environ.pop("ORCBOARD_SKILLS_CONFIG", None)
            self.assertEqual(wake.pool_script(), codex_pool)

        cfg_pool = tmp / "cfg-pool.py"
        cfg_pool.write_text("# cfg\n", encoding="utf-8")
        cfg = home / ".config" / "orcboard" / "skills.json"
        cfg.parent.mkdir(parents=True)
        cfg.write_text(json.dumps({"account-pool": str(cfg_pool)}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
            os.environ.pop("LEAD_POOL_SCRIPT", None)
            self.assertEqual(wake.pool_script(), cfg_pool)

        env_pool = tmp / "env-pool.py"
        env_pool.write_text("# env\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"HOME": str(home), "LEAD_POOL_SCRIPT": str(env_pool)}, clear=False):
            self.assertEqual(wake.pool_script(), env_pool)


if __name__ == "__main__":
    unittest.main()
