"""看板不再从自由对话、简报或工人回复里猜题（#285）。

待你回答的卡只有两个来源：领队的 `questions.json`，和终端里的选择框、工具审批。领队在聊天里怎么写（问句、固定词、
grilling 题块、重列旧题），简报模型猜出来的 `asks`／`waiting_on_owner`，状态文件里残留的 `lead_ask_records`，
都不再出卡；`questions.json` 的出卡、回答、重问、撤回，`parse_lead_waiting` 的「在等你、现在不用回的：」，终端选择题
和简报的 headline、operate 照旧。

「照旧」的几条放在一个挡掉 `domain.lead_asks`、`domain.question_text` 的子进程里跑：这两个模块删掉以后它们也得
能跑。
"""

import copy
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import board
import infer
import lead_questions
import watcher
from collect import transcript_reader
from domain import ask_cards, asks, owner_answers
from domain.workers import NO_FACTS
from store.tracker import Tracker
from tests.support import clock, fake_github, fake_herdr, run

ROOT = Path(__file__).resolve().parent.parent
THIS_FILE = Path(__file__).resolve().relative_to(ROOT).as_posix()

GUESS_MODULES = ("domain.lead_asks", "domain.question_text")

WID = "w1"
PANE = "w1:p1"
LEAD = "lead-shelf"
T0 = 1_780_000_000.0  # 固定的「现在」，2026-05-28


def iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def _snapshot(status):
    """一个工作区、一个领队的 Herdr 快照。"""
    return {
        "workspaces": [{"workspace_id": WID, "number": 1, "label": "书架整理"}],
        "tabs": [{"tab_id": "w1:t1", "label": LEAD, "workspace_id": WID}],
        "panes": [{"pane_id": PANE, "workspace_id": WID, "tab_id": "w1:t1", "cwd": "/srv/example/shelf"}],
        "agents": [{"pane_id": PANE, "workspace_id": WID, "tab_id": "w1:t1", "agent": "claude",
                    "agent_status": status, "name": LEAD, "cwd": "/srv/example/shelf"}],
    }


def _facts(text, *, messages=None, last_you_at=None, pending_tool=None):
    """领队最近一条话是 text 的采集结果；messages 不给时是一条更早的话加上 text。"""
    lead_at = iso(T0 - 60)
    if messages is None:
        messages = [{"text": "上午先把旧书清点完。", "at": iso(T0 - 1800)}, {"text": text, "at": lead_at}]
    facts = copy.deepcopy(NO_FACTS)
    facts["leads"] = {WID: {
        "fp": None,
        "last_you_at": last_you_at or iso(T0 - 3600),
        "last_exchange": None,
        "pane": PANE,
        "last_lead": {"text": text, "at": lead_at},
        "messages": messages,
    }}
    facts["lead_turns"] = {WID: {"last_reply": text, "pending_tool": pending_tool}}
    return facts


def _lead_of(built):
    for project in built.get("projects") or []:
        if (project.get("lead") or {}).get("name") == LEAD:
            return project["lead"]
    raise AssertionError(f"看板上没有 {LEAD} 那一行：{[p.get('id') for p in built.get('projects') or []]}")


def _open_records(tracker):
    """lead_ask_records 里有内容的工作区。"""
    return {wid: records for wid, records in tracker.lead_ask_records.items() if records}


# ---------------------------------------------------------------------------------------------- 子进程里跑的「照旧」

_PRELUDE = """
import json, sys
BLOCKED = {blocked!r}
for name in BLOCKED:
    sys.modules[name] = None  # 再 import 就是 ModuleNotFoundError，和删掉以后一样
try:
    import tests  # 测试守卫：不碰真状态、不连回环以外的地址（守卫自己也导入 infer）
    import tests.test_no_free_chat_guessing as scenarios
    result = getattr(scenarios, {scenario!r})()
except ImportError as e:
    if getattr(e, "name", None) not in BLOCKED:
        raise
    result = {{"blocked": e.name}}
print(json.dumps(result, ensure_ascii=False))
"""


QUESTIONS_DOC = {
    "version": 1,
    "updated_at": iso(T0 - 600),
    "lead": {"name": LEAD, "pane": PANE},
    "questions": [
        {"id": "Q5", "title": "图书角是否在周末开放", "body": "周末来借书的人多。", "reply": "choice",
         "options": [{"key": "A", "label": "开放", "detail": "周末安排一人值班。"},
                     {"key": "B", "label": "不开放", "detail": "只在工作日开。"}],
         "recommended": "A", "reason": "周末借书的人最多。", "asked_at": iso(T0 - 7200), "status": "open",
         "answer": None, "answered_at": None},
        {"id": "Q6", "title": "旧杂志放哪一层", "body": "书架第二层和第四层还有空位。", "reply": "text",
         "options": [], "recommended": None, "reason": "", "asked_at": iso(T0 - 7000), "status": "open",
         "answer": None, "answered_at": None},
        {"id": "Q7", "title": "要不要给书架贴颜色标签", "body": "", "reply": "choice",
         "options": [{"key": "A", "label": "贴", "detail": ""}, {"key": "B", "label": "不贴", "detail": ""}],
         "recommended": None, "reason": "", "asked_at": iso(T0 - 6800), "status": "withdrawn",
         "answer": None, "answered_at": None},
        {"id": "Q8", "title": "借书期限定几天", "body": "现在没有期限。", "reply": "choice",
         "options": [{"key": "A", "label": "十四天", "detail": ""}, {"key": "B", "label": "三十天", "detail": ""}],
         "recommended": "A", "reason": "", "asked_at": iso(T0 - 6600), "status": "open",
         "answer": None, "answered_at": None},
    ],
}


def _scenario_questions_file_cards():
    """用着 questions.json 的领队：出卡、已回答待确认、改写后重问、撤回的不出卡；聊天里另写的问句不算。"""
    parsed, error = lead_questions.parse(json.dumps(QUESTIONS_DOC, ensure_ascii=False))
    assert error is None, error
    chat_text = "需要你回：旧报纸要不要一起回收？\n\n回收站周三来收。"
    facts = _facts(chat_text, last_you_at=iso(T0 - 7200))
    facts["lead_questions"] = {WID: {
        "present": True, "error": None, "path": "/srv/example/shelf/.scratch/coord/questions.json",
        "lead_pane": PANE, "updated_at": QUESTIONS_DOC["updated_at"], "cards": lead_questions.cards(parsed),
    }}
    tracker = Tracker()
    tracker.lead_answers[WID] = {
        # Q6 的回答在领队最近一条话之后发出：已发给领队，待它确认。
        "file:Q6": {"text": "放第二层", "answer": "放第二层", "reply": "放第二层", "at": iso(T0 - 30),
                    "question": "旧杂志放哪一层", "from_at": iso(T0 - 7000)},
        # Q8 的回答发出后领队改写了题面（指纹变了）：重问。
        "file:Q8": {"option": 1, "answer": "B", "reply": "选 B：三十天", "at": iso(T0 - 3000),
                    "question": "借书期限定几天", "from_at": iso(T0 - 6600), "fingerprint": "题面改写前的指纹"},
    }
    lead = _lead_of(board.build_board(_snapshot("idle"), tracker, T0, facts))
    report = lead.get("report") or {}
    return {
        "cards": [
            {key: card.get(key) for key in (
                "ask_id", "source", "awaiting_confirm", "confirm_status", "reasked", "reasked_reason",
                "previous_answer",
            )}
            for card in report.get("asks") or []
        ],
        "open_asks": lead.get("open_asks"),
        "question": lead.get("question"),
        "waiting_on_owner": report.get("waiting_on_owner"),
    }


def _scenario_kept_helpers():
    """parse_lead_waiting、split_answered_asks、对话保留期和最近的领队话，离开猜题模块照样能用。"""
    from collect import transcript_reader as reader_module  # 导入 CHAT_RETENTION_SECONDS（#285 同一规则）

    message = (
        "在跑：#117 实现中（第 1 轮）\n"
        "\n"
        "在等你、现在不用回的：\n"
        "- #120 借书登记页等你在手机上点一遍\n"
        "  看完回我一句就行\n"
        "- **书架标签**的样子等你挑\n"
        "\n"
        "其余照计划走。"
    )
    answered = [
        {"question": "图书角是否在周末开放", "answer": "开放", "at": iso(T0 - 600), "ask_id": "file:Q5"},
        {"question": "旧杂志放哪一层？", "answer": "放第二层", "at": iso(T0 - 300)},
    ]
    kept, notes = ask_cards.split_answered_asks(
        [
            {"q": "Q5", "title": "图书角是否在周末开放", "question": "图书角是否在周末开放", "ask_id": "file:Q5"},
            {"question": "旧杂志放哪一层？", "from_at": iso(T0 - 900)},
            {"question": "借书期限定几天？", "from_at": iso(T0 - 900)},
        ],
        answered,
        T0,
    )
    chat = [
        {"who": "lead", "text": "八天前说的话", "at": iso(T0 - 8 * 86400)},
        {"who": "you", "text": "先把旧书清点完", "at": iso(T0 - 3600)},
        {"who": "lead", "text": "清点完了，四十本。", "at": iso(T0 - 1800)},
    ]
    return {
        "waiting": owner_answers.parse_lead_waiting(message),
        "kept": [ask.get("question") for ask in kept],
        "notes": [(note["question"], note["answer"]) for note in notes],
        "retention": reader_module.CHAT_RETENTION_SECONDS,
        "recent": owner_answers.recent_leads(chat, T0),
    }


def _scenario_import_callers():
    """引用过猜题模块的那些模块，删掉猜题模块后都还导入得了。"""
    import importlib

    names = [
        "board", "infer", "watcher", "jobs.poll", "jobs.inferrer", "act.send", "act.lead_monitor",
        "domain.asks", "domain.ask_cards", "domain.owner_answers", "domain.glance", "domain.lead",
        "store.tracker", "collect.transcript_reader", "web.app",
    ]
    for name in names:
        importlib.import_module(name)
    return {"imported": names}


# ---------------------------------------------------------------------------------------------- 用例


class GuessModulesGoneTest(unittest.TestCase):
    """验收 1：两个猜题模块从仓库里没了，也没有谁再导入、调用它们。"""

    def test_guess_modules_no_longer_exist(self):
        for name in GUESS_MODULES:
            with self.subTest(module=name):
                path = ROOT / (name.replace(".", "/") + ".py")
                self.assertFalse(path.exists(), f"{path.relative_to(ROOT)} 还在仓库里")
                self.assertIsNone(importlib.util.find_spec(name), f"{name} 还导入得了")

    def test_no_python_file_imports_or_calls_the_guess_modules(self):
        """仓库里登记的 .py 文件（这份测试除外）不写 `domain.lead_asks`、`from domain import question_text`、
        `question_text.xxx(...)`、`domain/lead_asks.py` 这类指向两个模块的引用。"""
        listed = subprocess.run(
            ["git", "ls-files", "-z", "--", "*.py"], cwd=ROOT, capture_output=True, timeout=clock.COMMAND_TIMEOUT,
        )
        self.assertEqual(listed.returncode, 0, listed.stderr.decode("utf-8", "replace"))
        names = r"(?:lead_asks|question_text)"
        patterns = [
            re.compile(rf"\bdomain\.{names}\b"),
            re.compile(rf"\bdomain/{names}\.py\b"),
            re.compile(rf"(?<![\w.]){names}\s*\."),
            re.compile(rf"^\s*from\s+(?:domain|\.+)\s+import\s+[^\n(]*\b{names}\b", re.M),
        ]
        paren_import = re.compile(r"^\s*from\s+(?:domain|\.+)\s+import\s*\(([^)]*)\)", re.M)
        offenders = []
        for rel in sorted(filter(None, listed.stdout.decode("utf-8").split("\0"))):
            path = ROOT / rel
            if rel == THIS_FILE or not path.is_file():
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
            hits = [m.group(0).strip() for p in patterns for m in p.finditer(text)]
            hits += [m.group(0).strip() for m in paren_import.finditer(text) if re.search(rf"\b{names}\b", m.group(1))]
            if hits:
                offenders.append(f"{rel}: {sorted(set(hits))}")
        self.assertEqual(offenders, [], "还有文件引用已删的猜题模块")

    def test_docs_point_at_what_exists(self):
        """改答题卡前要读的指引和契约说明不再点名已删的文件；禁猜题的 ADR 就位。"""
        pointers = (
            "AGENTS.md",
            "docs/lead-reply-format.md",
            "docs/contract/lead-board.md",
            "skills/lead/contract/docs/contract/lead-board.md",
            "docs/contract/schemas/board/lead.json",
        )
        stale = []
        for rel in pointers:
            text = (ROOT / rel).read_text(encoding="utf-8")
            for gone in ("domain/lead_asks.py", "domain/question_text.py"):
                if gone in text:
                    stale.append(f"{rel} 还写着 {gone}")
        self.assertEqual(stale, [])
        adr = ROOT / "docs" / "adr" / "0011-no-free-chat-question-guessing.md"
        self.assertTrue(adr.is_file(), f"{adr.relative_to(ROOT)} 不在")
        self.assertIn("questions.json", adr.read_text(encoding="utf-8"))


class BoardMakesNoGuessedCardTest(unittest.TestCase):
    """验收 2：没有 questions.json、没有终端选择框或审批时，领队说什么都不出待答卡。"""

    def assert_no_guessed_card(self, lead, guessed=None):
        report = lead.get("report")
        self.assertEqual((report or {}).get("asks") or [], [], "看板从领队的话里猜出了待答卡")
        if report is not None:
            # 页面和 /api/board 还读这两个字段：留着，但只能是空的。
            self.assertEqual(report.get("waiting_on_owner"), "")
            self.assertIs(report.get("waiting_answered"), False)
        self.assertNotIn("original_text", json.dumps(lead, ensure_ascii=False))
        self.assertEqual(lead.get("open_asks"), 0)
        question = str(lead.get("question") or "")
        self.assertFalse(question.startswith("lead 请你决定："), question)
        if guessed:
            self.assertNotIn(guessed, question)

    def test_free_chat_lead_message_makes_no_card(self):
        full = (
            "❓ **Q3** - **旧书要不要捐给社区图书角？**: 一共四十本，品相都还行。\n"
            "- **好处**：腾出半排书架。\n"
            "- **坏处**：以后想翻就得去社区借。\n"
            "➡️ 选「是」，四十本都捐。"
        )
        relisted = "需要你回：Q3\n\n还没回答的问题：\n- Q3 旧书要不要捐给社区图书角？"
        cases = [
            ("首行要你回的问句", "需要你回：书架要不要按作者重排？\n\n按作者排找书快，但要先搬一次书。", "idle", None,
             "按作者重排"),
            ("要你回固定词", "只是告诉你，不用回。\n\n- 书架标签贴好后回我「贴好了」。", "idle", None, "贴好了"),
            ("完整的 grilling 题块", full, "idle", None, "捐给社区图书角"),
            ("重列旧题，前面有完整题块", relisted, "idle",
             [{"text": full, "at": iso(T0 - 1800)}, {"text": relisted, "at": iso(T0 - 60)}], "捐给社区图书角"),
            ("Herdr 说在等、没有选择框也没有审批", "已把第一排书架清空，等你看一眼。", "blocked", None, None),
        ]
        for name, text, status, messages, guessed in cases:
            with self.subTest(case=name):
                tracker = Tracker()
                lead = _lead_of(board.build_board(_snapshot(status), tracker, T0, _facts(text, messages=messages)))
                self.assert_no_guessed_card(lead, guessed)
                self.assertEqual(_open_records(tracker), {}, "看板还往 lead_ask_records 里写猜出来的题")

    def test_stored_brief_guesses_make_no_card(self):
        headline = "第一排清空，等你定排序"
        briefs = {
            "简报写了 waiting_on_owner": {"waiting_on_owner": "定书架按作者还是按类别排（#12）", "asks": []},
            "简报猜了 asks": {"waiting_on_owner": "", "asks": [{
                "question": "书架按作者排还是按类别排？", "quote": "按作者还是按类别排，你定", "from_at": iso(T0 - 60),
                "recommend": "按类别", "kind": "choice", "recommended": 1,
                "options": [{"label": "按作者", "reply": "按作者"}, {"label": "按类别", "reply": "按类别"}],
            }]},
        }
        for name, guessed in briefs.items():
            with self.subTest(case=name):
                tracker = Tracker()
                tracker.lead_reports[WID] = {"pane": PANE, "fp": None, "made_at": iso(T0 - 30), "report": {
                    "headline": headline, "done": [], "next": "", "covered_at": iso(T0 - 60), "operate": "",
                    **guessed,
                }}
                facts = _facts("第一排清空了，按作者还是按类别排，你定。")
                lead = _lead_of(board.build_board(_snapshot("idle"), tracker, T0, facts))
                self.assertEqual((lead.get("report") or {}).get("headline"), headline, "简报的 headline 不该跟着没了")
                self.assert_no_guessed_card(lead, "按作者")

    def test_brief_operate_shows_once_guessed_asks_are_gone(self):
        """简报同时有 operate 和猜出来的 asks：猜的题不出卡，「待你操作」照常出来。"""
        operate = "在领队终端执行 make clean-samples，清空示例目录"
        tracker = Tracker()
        tracker.lead_reports[WID] = {"pane": PANE, "fp": None, "made_at": iso(T0 - 30), "report": {
            "headline": "示例目录待清空", "waiting_on_owner": "", "done": [], "next": "", "covered_at": iso(T0 - 60),
            "operate": operate,
            "asks": [{"question": "旧报纸要不要一起回收？", "quote": "旧报纸要不要一起回收", "from_at": iso(T0 - 60),
                      "kind": "choice", "options": [{"label": "是", "reply": "是"}, {"label": "不是", "reply": "不是"}]}],
        }}
        said = "旧报纸要不要一起回收？另外请你在领队终端执行 make clean-samples，清空示例目录。"
        lead = _lead_of(board.build_board(_snapshot("idle"), tracker, T0, _facts(said)))
        self.assert_no_guessed_card(lead, "旧报纸")
        self.assertEqual((lead.get("operate") or {}).get("text"), operate)
        self.assertEqual(lead.get("question"), f"待你操作：{operate}")

    def test_leftover_ask_records_make_no_card_and_stay_as_saved(self):
        """状态文件里残留的 lead_ask_records：不再出卡，也不被改写（留着给旧状态文件和清理工具读）。"""
        leftover = {WID: {
            "rec-open": {"ask": {"question": "旧报纸要不要一起回收？", "from_at": iso(T0 - 7200), "kind": "choice",
                                 "options": [{"label": "是", "reply": "是"}, {"label": "不是", "reply": "不是"}],
                                 "recommend": "是", "pro": "腾出地方", "con": "要多跑一趟"},
                         "cleared": None},
            "rec-done": {"ask": {"question": "旧杂志放哪一层？", "from_at": iso(T0 - 9000), "kind": "input",
                                 "options": []},
                         "cleared": {"reason": "answered", "at": iso(T0 - 8000)}},
        }}
        cases = [
            ("领队被 Herdr 判为在等", "blocked", None),
            ("领队空闲、有一份没列题的简报", "idle", {"headline": "清点进行中", "waiting_on_owner": "", "asks": [],
                                               "done": [], "next": "", "covered_at": iso(T0 - 60), "operate": ""}),
        ]
        for name, status, brief in cases:
            with self.subTest(case=name):
                tracker = Tracker()
                tracker.lead_ask_records = copy.deepcopy(leftover)
                if brief:
                    tracker.lead_reports[WID] = {"pane": PANE, "fp": None, "made_at": iso(T0 - 30), "report": brief}
                lead = _lead_of(board.build_board(_snapshot(status), tracker, T0, _facts("清点进行中。")))
                self.assert_no_guessed_card(lead, "旧报纸")
                self.assertEqual(tracker.lead_ask_records, leftover)


class QuestionsFileStillWorksTest(unittest.TestCase):
    """验收 2、5 里「照旧」的部分：在挡掉两个猜题模块的子进程里跑真代码。"""

    def without_guess_modules(self, scenario):
        env = {key: value for key, value in os.environ.items() if not key.startswith("HERDR_")}
        code = _PRELUDE.format(blocked=GUESS_MODULES, scenario=scenario)
        proc = subprocess.run(
            [sys.executable, "-B", "-c", code], cwd=ROOT, env=env, capture_output=True, text=True,
            encoding="utf-8", timeout=clock.COMMAND_TIMEOUT,
        )
        self.assertEqual(proc.returncode, 0, f"{scenario} 在挡掉猜题模块的进程里出错：\n{proc.stderr[-3000:]}")
        result = json.loads(proc.stdout.strip().splitlines()[-1])
        if "blocked" in result:
            self.fail(f"{scenario}：要保留的行为还离不开已删的 {result['blocked']}")
        return result

    def test_callers_import_without_guess_modules(self):
        result = self.without_guess_modules("_scenario_import_callers")
        self.assertIn("web.app", result["imported"])

    def test_questions_file_cards_answer_reask_and_withdraw(self):
        result = self.without_guess_modules("_scenario_questions_file_cards")
        self.assertEqual(result["cards"], [
            {"ask_id": "file:Q5", "source": "file", "awaiting_confirm": False, "confirm_status": None,
             "reasked": None, "reasked_reason": None, "previous_answer": None},
            {"ask_id": "file:Q6", "source": "file", "awaiting_confirm": True, "confirm_status": "已回答待确认",
             "reasked": None, "reasked_reason": None, "previous_answer": None},
            {"ask_id": "file:Q8", "source": "file", "awaiting_confirm": False, "confirm_status": None,
             "reasked": True, "reasked_reason": "rewritten", "previous_answer": "选 B：三十天"},
        ])
        self.assertEqual(result["open_asks"], 2)
        self.assertEqual(
            result["question"],
            "lead 请你决定：图书角是否在周末开放\n\n周末来借书的人多。\n\n- A. 开放：周末安排一人值班。\n- B. 不开放：只在工作日开。",
        )
        self.assertEqual(result["waiting_on_owner"], "")

    def test_waiting_list_answer_notes_and_recent_leads(self):
        result = self.without_guess_modules("_scenario_kept_helpers")
        self.assertEqual(result["waiting"], [
            {"text": "#120 借书登记页等你在手机上点一遍 看完回我一句就行", "issue": 120},
            {"text": "书架标签的样子等你挑", "issue": None},
        ])
        self.assertEqual(result["kept"], ["借书期限定几天？"])
        self.assertEqual(result["notes"], [["图书角是否在周末开放", "开放"], ["旧杂志放哪一层？", "放第二层"]])
        self.assertEqual(result["retention"], 7 * 86400)
        self.assertEqual(result["recent"], [{"text": "清点完了，四十本。", "at": iso(T0 - 1800)}])


class BriefNoGuessTest(unittest.TestCase):
    """验收 3：简报不再让模型猜 asks／waiting_on_owner／resolved／withdrawn，只留 headline、operate 等。"""

    GUESSED_FIELDS = ("asks", "waiting_on_owner", "resolved", "withdrawn")

    def assert_prompt_asks_no_guess(self, system):
        for token in (*self.GUESSED_FIELDS, "ask_ref", "waiting_ref", "quote"):
            self.assertIsNone(
                re.search(rf"(?<![A-Za-z_]){token}(?![A-Za-z_])", system),
                f"简报提示词还在教模型写 {token}",
            )

    def test_report_schema_and_prompt_drop_guessed_fields(self):
        self.assertIn("headline", infer.REPORT_SCHEMA["required"])
        self.assertIn("operate", infer.REPORT_SCHEMA["properties"])
        for field in self.GUESSED_FIELDS:
            with self.subTest(field=field):
                self.assertNotIn(field, infer.REPORT_SCHEMA["required"])
                self.assertNotIn(field, infer.REPORT_SCHEMA["properties"])
        self.assert_prompt_asks_no_guess(infer.REPORT_SYSTEM)

    def test_brief_lead_returns_no_guessed_asks_and_keeps_headline_and_operate(self):
        calls = []

        def fake_model(model, prompt, system=None, schema=None, timeout=None, fallback_model=None):
            calls.append({"prompt": prompt, "system": system, "schema": schema})
            # 模型照旧格式多写了猜题字段：一律不采用。
            out = {
                "headline": "第一排书架清空了",
                "waiting_on_owner": "定书架按作者还是按类别排（#12）",
                "asks": [{"from": 2, "quote": "按作者还是按类别排，你定", "question": "书架按作者排还是按类别排？",
                          "kind": "choice", "recommended": 1,
                          "options": [{"label": "按作者", "reply": "按作者"}, {"label": "按类别", "reply": "按类别"}]}],
                "resolved": [],
                "withdrawn": ["p1"],
                "operate": "在领队终端执行 make clean-samples，清空示例目录",
                "done": ["旧书清点完"],
                "next": ["贴书架标签"],
            }
            return out, {"model": "claude:haiku", "seconds": 0.2, "cost": 0.0}

        chat = [
            {"who": "you", "text": "先把旧书清点完", "at": iso(T0 - 3600)},
            {"who": "lead", "text": "第一排清空了。按作者还是按类别排，你定。清空示例目录要你在领队终端执行 make clean-samples。",
             "at": iso(T0 - 1800)},
        ]
        previous = {
            "headline": "清点中",
            "waiting_on_owner": "定旧报纸要不要回收",
            "covered_at": iso(T0 - 7200),
            "asks": [{"question": "旧杂志放哪一层？", "quote": "旧杂志放哪一层", "from_at": iso(T0 - 9000)}],
        }
        with mock.patch.object(infer, "call_with_fallback", fake_model):
            report, _cost = infer.brief_lead(chat, previous, T0)

        self.assertEqual(report["headline"], "第一排书架清空了")
        self.assertEqual(report["operate"], "在领队终端执行 make clean-samples，清空示例目录")
        self.assertEqual(report["done"], ["旧书清点完"])
        self.assertEqual(report["next"], ["贴书架标签"])
        self.assertEqual(report["covered_at"], iso(T0 - 1800))
        self.assertEqual(report["asks"], [])
        self.assertEqual(report["waiting_on_owner"], "")
        self.assertEqual(report["cleared"], [])
        self.assertEqual(len(calls), 1)
        prompt = calls[0]["prompt"]
        for carried in ("旧杂志放哪一层", "定旧报纸要不要回收", "ask_ref", "waiting_ref"):
            self.assertNotIn(carried, prompt, "上一份简报猜的题还被续传给模型")
        self.assert_prompt_asks_no_guess(calls[0]["system"])
        for field in self.GUESSED_FIELDS:
            self.assertNotIn(field, calls[0]["schema"].get("properties") or {})


class QuestionLineNoGuessTest(unittest.TestCase):
    """验收 3、5：领队那一行的问题只来自卡片、终端选择题和审批，不从领队的话里抽问句。"""

    def test_lead_question_never_comes_from_the_last_reply(self):
        reply = "第一排清空了。\n\n书架要不要按作者重排？"
        self.assertEqual(asks.resolve_lead_question(None, reply, None, "idle"), "lead 正在等你的回复")
        self.assertEqual(
            asks.resolve_lead_question({"asks": [], "stale": False}, reply, None, "blocked"), "lead 正在等你的回复",
        )

    def test_terminal_question_is_shown_as_asked(self):
        def ask(question):
            return {"name": "AskUserQuestion", "id": "toolu_shelf_1", "input": {"questions": [{"question": question}]}}

        self.assertEqual(
            asks.resolve_lead_question(None, None, ask("  先说明一下：左边那块缺两本书。先做哪一边？  "), "blocked"),
            "lead 请你决定：先说明一下：左边那块缺两本书。先做哪一边？",
        )
        long_question = (  # 77 个字，只留前 60 个
            "图书角周末开放以后要安排人值班，值班的人从现有的三位志愿者里轮流出，还是另外再招两位新的志愿者来专门负责周末，"
            "招新的话每月要多出一笔交通补贴，你定哪一种？"
        )
        self.assertEqual(
            asks.resolve_lead_question(None, None, ask(long_question), "blocked"),
            "lead 请你决定：图书角周末开放以后要安排人值班，值班的人从现有的三位志愿者里轮流出，还是另外再招两位新的志愿者来专门负责周末，"
            "招新的话每…",
        )
        self.assertEqual(
            asks.resolve_lead_question(None, None, {"name": "Bash", "id": "toolu_shelf_2", "input": {}}, "blocked"),
            "lead 在终端等你批准：Bash",
        )
        card = {"asks": [{"question": "图书角是否在周末开放", "answered": False}], "stale": False}
        self.assertEqual(asks.resolve_lead_question(card, None, None, "idle"), "lead 请你决定：图书角是否在周末开放")


class AnswerMatchingIsExactTest(unittest.TestCase):
    """验收 3、5：认「这道题答过了」只按同一个编号或去掉首尾空白后一字不差的题面，不再按相似度。"""

    def test_matching_answer_needs_the_same_question(self):
        answered = [
            {"question": "书架要不要按作者重排？", "answer": "是", "at": iso(T0 - 600)},
            {"question": "旧杂志放哪一层？", "answer": "放第二层", "at": iso(T0 - 300)},
        ]
        self.assertEqual(asks.matching_answer("书架要不要按作者重排？", answered, T0), answered[0])
        self.assertEqual(asks.matching_answer("  旧杂志放哪一层？\n", answered, T0), answered[1])
        self.assertIsNone(asks.matching_answer("书架要不要按作者重新排列？", answered, T0))
        self.assertIsNone(asks.matching_answer("旧杂志放在哪一层？", answered, T0))

    def test_answer_notes_skip_a_merely_similar_question(self):
        answered = [{"question": "旧杂志放哪一层？", "answer": "放第二层", "at": iso(T0 - 300)}]
        kept, notes = ask_cards.split_answered_asks(
            [{"question": "旧杂志放在哪一层？", "from_at": iso(T0 - 900)},
             {"question": "旧杂志放哪一层？", "from_at": iso(T0 - 900)}],
            answered,
            T0,
        )
        self.assertEqual([ask["question"] for ask in kept], ["旧杂志放在哪一层？"])
        self.assertEqual([(note["question"], note["answer"]) for note in notes], [("旧杂志放哪一层？", "放第二层")])

    def test_record_answered_dedupes_only_the_same_question_or_id(self):
        tracker = Tracker()
        self.assertTrue(tracker.record_answered(WID, "书架要不要按作者重排？", "是", iso(T0)))
        self.assertFalse(tracker.record_answered(WID, "  书架要不要按作者重排？ ", "是", iso(T0 + 10)))
        self.assertTrue(tracker.record_answered(WID, "书架要不要按作者重新排列？", "是", iso(T0 + 20)))
        self.assertTrue(tracker.record_answered(WID, "图书角是否在周末开放", "开放", iso(T0 + 30), ask_id="file:Q5"))
        self.assertFalse(tracker.record_answered(WID, "图书角周末要不要开门", "开放", iso(T0 + 40), ask_id="file:Q5"))
        self.assertEqual(
            [(record["question"], record["answer"]) for record in tracker.lead_answered[WID]],
            [("书架要不要按作者重排？", "是"), ("书架要不要按作者重新排列？", "是"), ("图书角是否在周末开放", "开放")],
        )


class OwnerAnswerParsersGoneTest(unittest.TestCase):
    """验收 5：domain/owner_answers.py 不再从 Owner 的聊天里认「回答「Q」：A」，只留对话保留期、最近的领队话和
    「在等你、现在不用回的：」。"""

    def test_chat_answer_parsers_are_gone(self):
        self.assertEqual(owner_answers.CHAT_RETENTION_SECONDS, 7 * 86400)
        self.assertTrue(callable(owner_answers.recent_leads))
        self.assertTrue(callable(owner_answers.parse_lead_waiting))
        for name in ("owner_answers", "answered_questions"):
            with self.subTest(name=name):
                self.assertFalse(hasattr(owner_answers, name), f"domain/owner_answers.py 还有 {name}")


class _OneTranscript:
    """定位器替身：每个 AI 都对到同一份 transcript。"""

    def __init__(self, path):
        self.path = path

    def find(self, agent, **_kw):
        return self.path


class WorkerReplyNoGuessTest(unittest.TestCase):
    """要做的事：watcher 不再从停下来的工人最后一句话里猜它在问你。"""

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="orcboard-noguess-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        fake_herdr.install_fake_herdr(fake_herdr.new_world(self.tmp / "herdr"))
        fake_github.install_fake_gh(fake_github.new_world(self.tmp / "gh" / "state.json"))

    def test_stopped_worker_question_is_not_taken_as_asking_you(self):
        cwd = self.tmp / "wt" / "orc-x7"
        cwd.mkdir(parents=True)
        transcript = self.tmp / "orc-x7.jsonl"
        at = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - 120))
        records = [
            {"type": "user", "timestamp": at, "message": {"role": "user", "content": "把第三段的数字核对一遍"}},
            {"type": "assistant", "timestamp": at, "message": {"role": "assistant", "content": [
                {"type": "text", "text": "第三段核对完了，有两处数字对不上。\n\n要不要我直接按原始表格改掉？"},
            ]}},
        ]
        transcript.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")
        snap = {
            "workspaces": [{"workspace_id": WID, "number": 1, "label": "demo"}],
            "tabs": [], "panes": [],
            "agents": [{"pane_id": "w1:p3", "workspace_id": WID, "tab_id": "w1:t3", "agent": "claude",
                        "agent_status": "done", "name": "orc-x7", "cwd": str(cwd)}],
        }
        seen = watcher.Watcher(
            locator=_OneTranscript(transcript), reader=transcript_reader.Reader(),
            run_roots=[str(self.tmp / "runs")], screen=lambda pane: "",
        ).collect(snap, {}, time.time())
        self.assertIn("w1:p3", seen["stopped"], "夹具：watcher 没读到这份 transcript")
        self.assertFalse((seen["replies"].get("w1:p3") or {}).get("asks"), "watcher 还从工人的话里猜它在问你")


if __name__ == "__main__":
    unittest.main()
