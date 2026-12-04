"""速览回包里的 relay_steps（#41）：接力还在跑的单，每张是哪一步，发给页面。

聊天页页头和工人分组要知道「这张单的接力还在跑」，才不会把它写成等待领队处理。后台每张进行中的单是哪一步早就
算好了（domain/glance.py 的 index 里的 relay_step），只是没有放进回包。这里核的是 `project_glance` 的回包：

- `relay_steps` 形如 {"<单号>": "<step>"}，键是字符串的单号，值是接力记录里的 step 原样；
- 收的是「进行中」组里接力还在跑的每一张单，不受每组 5 条（GLANCE_LIMIT）的截断；
- 已合入（step 是 merged）的、进程已经退出的不收；单子已关闭的、还在排队等工人位的不在「进行中」组里，也不收；
- 没有接力时是 {}。

另核约定：docs/contract/schemas/board/top.json 的 glance 登记了 relay_steps（对象，值是字符串，不是必填）。
看板自己产出的数据按严格模式校验，没登记的字段会报「约定里没有这个字段」。

怎么造数据：`gh`（工单、PR）和接力记录都由下面的函数现造，仓库名、网址是虚构的。接力记录的样子照
watcher.py 的 `_relay_fact`：{"step", "pid"}，排队时多一个 capacity_wait。哪些接力还在跑，由真的
`collect.relays.running_relays` 判，和 board.py 调 `project_glance` 时一样，不打桩：活着的进程用本测试进程自己的
进程号；已经退出的进程用 2**31 - 1，Linux 和 macOS 给不出这么大的进程号，所以一定没有这个进程。

标了「不变式」的用例今天就通过，实现以后必须照旧通过；其余用例今天不通过，等实现。
"""

import importlib.util
import os
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from collect.relays import alive
from domain.glance import GLANCE_LIMIT, project_glance
from domain.relays import RELAY_QUEUED, running_relays
from store.tracker import Tracker

ROOT = Path(__file__).resolve().parent.parent
CONTRACT_CHECK = ROOT / "tools" / "contract_check.py"

WORKSPACE = "w1"
SLUG = "example-org/example-board"
NOW_AT = datetime(2026, 11, 17, 16, 0, tzinfo=timezone.utc)
NOW = NOW_AT.timestamp()

LIVE_PID = os.getpid()
GONE_PID = 2**31 - 1

GLANCE_REF = "#/$defs/project/properties/glance"
MISSING = "回包里没有 relay_steps 字段"


def _iso(minutes_ago):
    return (NOW_AT - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def open_issue(number, title, minutes_ago=30):
    return {"state": "OPEN", "title": title, "url": f"https://example.com/issues/{number}", "closed_at": None,
            "updated_at": _iso(minutes_ago)}


def closed_issue(number, title, minutes_ago=20):
    return {"state": "CLOSED", "state_reason": "COMPLETED", "title": title,
            "url": f"https://example.com/issues/{number}", "closed_at": _iso(minutes_ago),
            "updated_at": _iso(minutes_ago)}


def github(issues, prs=None, closing=None):
    """看板读到的 GitHub 数据：一个项目、一个仓库。issues 是 {单号: 工单}。"""
    return {"repos": {WORKSPACE: SLUG}, "issues": {SLUG: dict(issues)}, "prs": {SLUG: dict(prs or {})},
            "closing": {SLUG: dict(closing or {})}}


def relay(step, pid=LIVE_PID, **more):
    """一条接力记录，照 watcher.py 的 _relay_fact。"""
    return {"step": step, "pid": pid, **more}


def window(name, issue, word, status="working"):
    """一个工人窗口，挂在一张单上。"""
    return {"worker": True, "name": name, "pane": f"{WORKSPACE}:{name}", "worker_issue": issue, "status": status,
            "role": {"word": word, "kind": "worker"}, "model": "model-a", "title": ""}


def glance_of(gh, records=None, workers=()):
    """照 board.py 的调法取一个项目的速览：还在跑的接力由真的 running_relays 判。"""
    rows = []
    return project_glance(SLUG, gh, rows, Tracker(), NOW, rows, (), (), False, workers=list(workers),
                          relays=running_relays(records), relay_records=records)


def shown(glance, group):
    return [item["number"] for item in glance["groups"][group]["items"]]


class RelayStepsTest(unittest.TestCase):
    """`project_glance` 回包的 relay_steps。"""

    maxDiff = None

    def steps(self, glance):
        self.assertTrue("relay_steps" in glance, MISSING)
        return glance["relay_steps"]

    def test_process_numbers_used_by_the_fixtures(self):
        """不变式：造数据用的两个进程号，一个活着、一个没有这个进程。"""
        self.assertTrue(alive(LIVE_PID))
        self.assertFalse(alive(GONE_PID))

    def test_open_issues_with_a_running_relay_are_listed_with_their_step(self):
        gh = github({
            101: open_issue(101, "聊天页页头不再写等待领队处理", 45),
            102: open_issue(102, "工人分组补一栏接力运行中", 30),
            103: open_issue(103, "工单页补排序", 15),
        })
        records = {101: relay("waiting_implementer"), 102: relay("waiting_review")}
        # 101：接力在等实现的人，实现的窗口正在工作；102：没有窗口在工作，只有接力在跑；103：有窗口、没有接力。
        workers = [window("im-x101", 101, "实现"), window("tw-x102", 102, "测试", status="done"),
                   window("im-x103", 103, "实现")]
        glance = glance_of(gh, records, workers)
        self.assertEqual(sorted(shown(glance, "doing")), [101, 102, 103])
        self.assertEqual(self.steps(glance), {"101": "waiting_implementer", "102": "waiting_review"})

    def test_issues_cut_from_the_group_are_still_listed(self):
        """「进行中」组只显示 5 条，第 6、第 7 张也在 relay_steps 里。"""
        steps = ["waiting_test_writer", "waiting_implementer", "waiting_review", "reviewed", "merging",
                 "waiting_main_red", "waiting_fixer"]
        self.assertEqual(len(steps), GLANCE_LIMIT + 2)
        numbers = range(201, 201 + len(steps))
        gh = github({n: open_issue(n, f"第 {n - 200} 张接力在跑的单", 10 * (n - 200)) for n in numbers})
        records = {n: relay(step) for n, step in zip(numbers, steps)}
        glance = glance_of(gh, records)
        doing = glance["groups"]["doing"]
        self.assertEqual((len(doing["items"]), doing["more"], glance["doing"]), (GLANCE_LIMIT, 2, len(steps)))
        cut = sorted(set(numbers) - set(shown(glance, "doing")))
        self.assertEqual(len(cut), 2)
        listed = self.steps(glance)
        for number in cut:
            self.assertIn(str(number), listed, "被截掉的单不在 relay_steps 里")
        self.assertEqual(listed, {str(n): step for n, step in zip(numbers, steps)})

    def test_merged_relay_is_left_out(self):
        gh = github({
            301: open_issue(301, "合并后还没关的单", 40),
            302: open_issue(302, "还在等评审的单", 20),
        })
        records = {301: relay("merged"), 302: relay("waiting_review")}
        glance = glance_of(gh, records)
        self.assertEqual(shown(glance, "doing"), [302])
        self.assertEqual(self.steps(glance), {"302": "waiting_review"})

    def test_relay_whose_process_exited_is_left_out(self):
        gh = github({
            401: open_issue(401, "接力进程已经退出的单", 40),
            402: open_issue(402, "接力还在跑的单", 20),
        })
        records = {401: relay("waiting_review", pid=GONE_PID), 402: relay("post_merge_check")}
        glance = glance_of(gh, records)
        self.assertEqual(shown(glance, "doing"), [402])
        self.assertEqual(self.steps(glance), {"402": "post_merge_check"})

    def test_no_relays_gives_an_empty_mapping(self):
        gh = github({
            501: open_issue(501, "有人在实现的单", 40),
            502: open_issue(502, "还没人接的单", 20),
        })
        workers = [window("im-x501", 501, "实现")]
        for name, records in (("没有接力记录", None), ("接力记录是空的", {}),
                              ("接力都不在跑", {501: relay("merged"), 502: relay("reviewed", pid=GONE_PID)})):
            with self.subTest(name):
                self.assertEqual(self.steps(glance_of(gh, records, workers)), {})
        with self.subTest("调用时不传接力"):
            rows = []
            glance = project_glance(SLUG, gh, rows, Tracker(), NOW, rows, workers=workers)
            self.assertEqual(self.steps(glance), {})

    def test_closed_issue_is_left_out_while_its_relay_still_runs(self):
        """合并后单子已关闭、接力还在等主干的测试结果：这张单在「已完成」组，不在「进行中」组。"""
        gh = github(
            {601: closed_issue(601, "刚合并关闭的单"), 602: open_issue(602, "还在等评审的单", 20)},
            prs={88: {"state": "MERGED", "ci": "pass"}}, closing={601: [88]},
        )
        records = {601: relay("post_merge_check"), 602: relay("waiting_review")}
        glance = glance_of(gh, records)
        self.assertEqual((shown(glance, "closed"), shown(glance, "doing")), ([601], [602]))
        self.assertEqual(self.steps(glance), {"602": "waiting_review"})

    def test_queued_relay_is_left_out(self):
        """接力在排队等工人位、没有窗口在工作：这张单在「没人在做」组里写排队中，不在「进行中」组。"""
        gh = github({
            701: open_issue(701, "排队等工人位的单", 40),
            702: open_issue(702, "还在等评审的单", 20),
        })
        records = {701: relay("waiting_implementer", capacity_wait=True), 702: relay("waiting_review")}
        glance = glance_of(gh, records)
        self.assertEqual((shown(glance, "nobody"), shown(glance, "doing")), ([701], [702]))
        self.assertEqual(glance["groups"]["nobody"]["items"][0]["stage"], RELAY_QUEUED)
        self.assertEqual(self.steps(glance), {"702": "waiting_review"})


class GlanceContractTest(unittest.TestCase):
    """docs/contract/schemas/board/top.json 的 glance 登记了 relay_steps。"""

    maxDiff = None

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("contract_check_for_glance", CONTRACT_CHECK)
        checker = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(checker)
        cls.validator = checker.load_validator("board/top.json")

    def setUp(self):
        gh = github({
            801: open_issue(801, "聊天页页头不再写等待领队处理", 45),
            802: open_issue(802, "工人分组补一栏接力运行中", 30),
        })
        self.records = {801: relay("waiting_review"), 802: relay("reviewed")}
        self.glance = glance_of(gh, self.records, [window("rv-x801", 801, "评审")])

    def problems(self, glance):
        return self.validator.validate(glance, GLANCE_REF)

    def with_steps(self, steps):
        return dict(self.glance, relay_steps=steps)

    def without_steps(self):
        return {key: value for key, value in self.glance.items() if key != "relay_steps"}

    def test_validator_is_strict_for_the_board_output(self):
        """不变式：这份约定按产出侧校验，没登记的字段会报出来。"""
        self.assertTrue(self.validator.strict)
        problems = self.problems(dict(self.without_steps(), relay_stepz={"801": "waiting_review"}))
        self.assertEqual([path for _, path, _ in problems], ["$.relay_stepz"])

    def test_relay_steps_is_not_required(self):
        """不变式：没有 relay_steps 的回包照旧过约定（不放进 required）。"""
        self.assertEqual(self.problems(self.without_steps()), [])

    def test_relay_steps_of_text_passes(self):
        self.assertEqual(self.problems(self.with_steps({"801": "waiting_review", "802": "reviewed"})), [])

    def test_empty_relay_steps_passes(self):
        self.assertEqual(self.problems(self.with_steps({})), [])

    def test_a_step_that_is_not_text_is_refused(self):
        problems = self.problems(self.with_steps({"801": 7, "802": "reviewed", "803": None}))
        self.assertEqual(sorted(path for severity, path, _ in problems if severity == "error"),
                         ["$.relay_steps.801", "$.relay_steps.803"])

    def test_relay_steps_that_is_not_an_object_is_refused(self):
        for name, value in (("列表", ["waiting_review"]), ("字符串", "waiting_review")):
            with self.subTest(name):
                problems = self.problems(self.with_steps(value))
                self.assertEqual([(path, message) for _, path, message in problems if "约定里没有" in message], [])
                self.assertEqual(sorted({path for severity, path, _ in problems if severity == "error"}),
                                 ["$.relay_steps"])

    def test_the_real_glance_passes_the_contract(self):
        """真的回包带着 relay_steps，整份过约定。"""
        self.assertTrue("relay_steps" in self.glance, MISSING)
        self.assertEqual(self.glance["relay_steps"], {"801": "waiting_review", "802": "reviewed"})
        self.assertEqual(self.problems(self.glance), [])


if __name__ == "__main__":
    unittest.main()
