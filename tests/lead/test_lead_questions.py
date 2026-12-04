"""出题前先过一道「外行读者」，踩过的词进表由程序拦（issue #43）。

被测的是 skills/lead/scripts/questions.py 的 `ask`。除了「超时」那一条，都把命令行入口当子进程跑，
不读本机已投递的那份技能。

外行读者是桩，不调真的模型，测试不依赖本机装了 `claude`：

- 桩只经环境变量 `LEAD_LAY_READER_BIN` 接上：它的值是一个可执行文件的路径，顶替命令里的 `claude`，后面的参数
  照传。子进程的 PATH 只有一个空目录，所以实现不认这个变量就找不到任何读者，也碰不到本机真的 `claude`。
  变量要在调用时读，不在导入时读（「超时」那一条在本进程里换环境）。
- 桩把每次调用的启动参数、工作目录、启动时目录里有什么、收到的标准输入记进自己目录下的 reader-calls.jsonl，
  再按 reader-plan.json 回话。它自己的文件都在自己的目录里，不往工作目录写。
- 读者回的固定格式是一个 JSON 对象，五个键（单子没有写键名，这里定下来，实现的提示语要它照这个回）：
    can_choose          布尔：不看代码能不能选
    can_choose_reason   字符串：为什么能或不能
    unknown_words       字符串列表：看不懂的词，没有就是空列表
    knows_consequence   布尔：选错了会怎样，知不知道
    consequence_reason  字符串：后果是什么，或者为什么不知道
  三个判断键（can_choose、unknown_words、knows_consequence）缺了或者类型不对，就是「回的不是那三件」。
- 「超时」不真等 60 秒：在本进程里调 `questions.main`，让读者那个子进程的 `communicate(timeout=…)` 一上来就报
  到点了（`subprocess.run(..., timeout=…)` 走的也是它），并记下实现给的时限。桩是真起了的，被实现按超时结束掉。

题目、正文、选项、已有的题和决定都是编的（一个图书角）。词表、角色表在多数用例里读的是检出里真的那两份；
三条不变式的用例把整个技能目录拷到临时目录，换掉里面的 TALK.md 或 roles.json 再跑。

除了「新加的 7 个词」那条里标着「保持」的一行（单独的「名单」不拦，今天就是这样），其余的今天都不通过，等实现。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL = REPO_ROOT / "skills" / "lead"
SCRIPTS = SKILL / "scripts"
QUESTIONS = SCRIPTS / "questions.py"
ROLES_TABLE = SKILL / "roles.json"

# 不往检出里写 __pycache__。
sys.dont_write_bytecode = True
sys.path.insert(0, str(SCRIPTS))
import questions  # noqa: E402

READER_ENV = "LEAD_LAY_READER_BIN"
# 只防卡死：结论不看跑得快慢。
TIMEOUT = 300
# 单子写的时限。
READER_LIMIT_SECONDS = 60
# 「超时」那条的桩先睡这么久再回「没问题」：实现要是根本没给时限，等它睡完，用例照样判失败，不会一直挂着。
SLEEPY_READER_SECONDS = 20

LEAD_NAME = "lead-bookcorner"
LEAD_PANE = "w3:p2"

QID = "q-return-box"
TITLE = "是否在图书角门口加一个还书箱"
BODY_LINES = (
    "现在还书要等管理员在场，放学后来的人只能把书带回去。",
    "加了还书箱，随时能还；箱子每天早上清一次，清出来的书当天回架，逾期宽限照旧是三天。",
)
BODY = "\n\n".join(BODY_LINES)
OPTIONS = (
    {"key": "add", "label": "加还书箱，每天早上清一次", "detail": "随时都能还书"},
    {"key": "keep", "label": "保持现状，只在管理员在场时还书", "detail": "不用另外买箱子"},
)
RECOMMENDED = "add"
REASON = "省下管理员每天守着等人的时间"

WHY_CANNOT_CHOOSE = "要先看还书记录在程序里怎么存，才知道加了箱子会不会漏记"
UNKNOWN_WORDS = ("回架", "逾期宽限")
WHY_NO_CONSEQUENCE = "题里没说选了以后还能不能改回来，也没说书丢了算谁的"
OVERRIDE_REASON = "读者把馆里天天在用的说法当成了生词，交办人看得懂"

NO_VERDICT = "lay-reader: 没有结论"
NO_VERDICT_RE = re.compile(r"^lay-reader: 没有结论 (\S.*)$")
# decisions.md 的一行：`- <日期> <时间> …`，和 roles.py 记决定的写法一样；ledger.py 只认 `- ` 开头的行。
DECISION_LINE_RE = re.compile(r"^- \d{4}-\d{2}-\d{2} \d{2}:\d{2}(?: |$)")

# 已有的题：一道答过的，一道还开着的。
SEEDED_QUESTIONS = {
    "version": 1,
    "updated_at": "2026-11-30T09:12:00+08:00",
    "lead": {"name": LEAD_NAME, "pane": LEAD_PANE},
    "questions": [
        {
            "id": "q-shelf-label",
            "title": "选择哪种方式给书架贴标签",
            "body": "新书架下周到。标签现在定下来，到货当天就能贴。",
            "reply": "choice",
            "options": [
                {"key": "color", "label": "按颜色分区贴标签"},
                {"key": "number", "label": "按编号顺序贴标签", "detail": "和借书卡上的编号一致"},
            ],
            "recommended": "number",
            "reason": "和借书卡对得上，找书最快",
            "asked_at": "2026-11-28T16:40:00+08:00",
            "status": "answered",
            "answer": "按编号顺序贴标签",
            "answered_at": "2026-11-29T08:05:00+08:00",
        },
        {
            "id": "q-open-hours",
            "title": "是否把周六的开放时间延长到傍晚",
            "body": "周六下午来的人最多，现在四点就关门。",
            "reply": "choice",
            "options": [
                {"key": "extend", "label": "延长到傍晚六点", "detail": "要多排一位管理员"},
                {"key": "same", "label": "照旧四点关门"},
            ],
            "recommended": "extend",
            "reason": "周六下午来的人最多",
            "asked_at": "2026-11-30T09:12:00+08:00",
            "status": "open",
            "answer": None,
            "answered_at": None,
        },
    ],
}
SEEDED_DECISIONS = (
    "- 2026-11-28 16:45 CST 周六照常开放：管理员确认能到\n"
    "- 2026-11-29 08:10 CST 书架标签按编号贴：交办人已答复\n"
)

# 新加的 7 个词，每词一行：放在题目里都要被拦下。最后一行是「保持」：单独的「名单」不进表，照常放行。
NEW_WORD_TITLES = (
    ("私人名单", "是否把私人名单里的词也拿来核对告示"),
    ("逐句比对", "是否对新旧两版借书须知做逐句比对"),
    ("摘录", "选择哪种方式保存读书会的摘录"),
    ("语料", "是否把去年的留言也收进语料"),
    ("润色", "是否请人对开馆告示做润色"),
    ("换看板", "是否在月底前换看板"),
    ("合入后核对", "是否保留合入后核对这一步"),
)
PLAIN_LIST_TITLE = "是否把借书逾期名单贴在门口"

# 不变式用的词表：只有两个编出来的词，检出里那张表的词一个都没有。
MADE_UP_TALK = "\n".join([
    "# 跟 Owner 说话的规矩",
    "",
    "## 要先解释的词",
    "",
    "| 内部词 | 怎么讲清或换说法 |",
    "| --- | --- |",
    "| 青榆口 | 直接说是图书角朝东的那扇门 |",
    "| 回廊签 | 直接说是夹在书里的还书日期条 |",
    "",
])
MADE_UP_MODEL = "claude-haiku-0-0-lay-test"

STUB_READER = r'''"""外行读者的桩：记下启动参数、工作目录、目录里有什么、标准输入，再按 reader-plan.json 回话。"""
import json
import os
import sys
import time
from pathlib import Path

here = Path(__file__).resolve().parent
cwd = os.getcwd()
listing = sorted(os.listdir(cwd))
text = sys.stdin.buffer.read().decode("utf-8", "replace")
with open(here / "reader-calls.jsonl", "a", encoding="utf-8") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "cwd": cwd, "listing": listing, "stdin": text},
                         ensure_ascii=False) + "\n")
plan = json.loads((here / "reader-plan.json").read_text(encoding="utf-8"))
time.sleep(plan.get("sleep", 0))
sys.stdout.buffer.write(plan.get("stdout", "").encode("utf-8"))
sys.stderr.buffer.write(plan.get("stderr", "").encode("utf-8"))
sys.stdout.flush()
sys.exit(plan.get("exit", 0))
'''


def verdict(**changes) -> dict:
    """读者的一份回话；不改就是「能选、没有不懂的词、知道后果」。"""
    answer = {
        "can_choose": True,
        "can_choose_reason": "两个选项差在哪里，题里写清楚了",
        "unknown_words": [],
        "knows_consequence": True,
        "consequence_reason": "选错了只是还书不方便，以后可以再改",
    }
    answer.update(changes)
    return answer


def flag_values(argv: list[str], name: str) -> list[str]:
    """启动参数里某个开关带的值，认 `--x 值` 和 `--x=值` 两种写法；开关不在就是空列表。"""
    values = []
    for index, word in enumerate(argv):
        if word == name and index + 1 < len(argv):
            values.append(argv[index + 1])
        elif word.startswith(name + "="):
            values.append(word[len(name) + 1:])
    return values


def same_or_inside(path: Path, place: Path) -> bool:
    path, place = path.resolve(), place.resolve()
    return path == place or place in path.parents


def haiku_model(table_path: Path) -> str:
    """角色表里 haiku 那一项参数中 `--model` 后面的值。"""
    args = json.loads(table_path.read_text(encoding="utf-8"))["agents"]["haiku"]["args"]
    return args[args.index("--model") + 1]


def output_lines(res: subprocess.CompletedProcess) -> list[str]:
    return (res.stdout + "\n" + res.stderr).splitlines()


def lay_lines(res: subprocess.CompletedProcess) -> list[str]:
    return [line for line in output_lines(res) if line.startswith("lay-reader:")]


def shown(res: subprocess.CompletedProcess) -> str:
    return f"\n退出码：{res.returncode}\n标准输出：\n{res.stdout}\n标准错误：\n{res.stderr}"


class LayReaderCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-questions-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # 调用者的当前目录是项目的检出，协作目录在它里面，和平时一样。
        self.project = self.tmp / "bookcorner"
        self.coord = self.project / ".scratch" / "coord"
        self.home = self.tmp / "home"
        self.no_tools = self.tmp / "no-tools"
        self.reader_dir = self.tmp / "reader"
        for directory in (self.coord, self.home, self.no_tools, self.reader_dir):
            directory.mkdir(parents=True)
        self.questions_path = self.coord / "questions.json"
        self.decisions_path = self.coord / "decisions.md"
        (self.reader_dir / "reader_stub.py").write_text(STUB_READER, encoding="utf-8")
        self.reader = self.reader_dir / "reader"
        self.reader.write_text("\n".join([
            "#!/bin/sh",
            f'exec {shlex.quote(sys.executable)} -I {shlex.quote(str(self.reader_dir / "reader_stub.py"))} "$@"',
            "",
        ]), encoding="utf-8")
        self.reader.chmod(0o755)
        self.reader_bin = self.reader
        self.plan_reply(verdict())

    # ---------- 夹具 ----------

    def plan(self, **plan) -> None:
        (self.reader_dir / "reader-plan.json").write_text(json.dumps(plan, ensure_ascii=False), encoding="utf-8")

    def plan_reply(self, answer: dict) -> None:
        self.plan(stdout=json.dumps(answer, ensure_ascii=False) + "\n")

    def reader_calls(self) -> list[dict]:
        log = self.reader_dir / "reader-calls.jsonl"
        if not log.is_file():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def seed_questions(self) -> bytes:
        text = json.dumps(SEEDED_QUESTIONS, ensure_ascii=False, indent=2) + "\n"
        self.questions_path.write_text(text, encoding="utf-8")
        return self.questions_path.read_bytes()

    def seed_decisions(self, text: str = SEEDED_DECISIONS) -> bytes:
        self.decisions_path.write_text(text, encoding="utf-8")
        return self.decisions_path.read_bytes()

    def stored(self) -> dict[str, dict]:
        """questions.json 里现在的题，按编号取；文件不在就是空的。"""
        if not self.questions_path.is_file():
            return {}
        doc = json.loads(self.questions_path.read_text(encoding="utf-8"))
        return {question["id"]: question for question in doc["questions"]}

    def copy_skill(self) -> Path:
        """整个技能目录拷一份到临时目录，换里面的词表或角色表用；返回拷贝里的 questions.py。"""
        target = self.tmp / "skill-copy" / "lead"
        shutil.copytree(SKILL, target, ignore=shutil.ignore_patterns("__pycache__"))
        self.skill_copy = target
        return target / "scripts" / "questions.py"

    # ---------- 跑被测程序 ----------

    def child_env(self) -> dict[str, str]:
        """环境从头搭：不带调用者的 HERDR_*、LEAD_*；HOME 是空的临时目录；PATH 里什么命令都没有。"""
        env = {
            "PATH": str(self.no_tools),
            "HOME": str(self.home),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            READER_ENV: str(self.reader_bin),
        }
        if os.environ.get("TMPDIR"):
            env["TMPDIR"] = os.environ["TMPDIR"]
        return env

    def common_args(self) -> list[str]:
        return ["--coord-dir", str(self.coord), "--pane", LEAD_PANE, "--name", LEAD_NAME]

    def run_questions(self, *args: str, script: Path = QUESTIONS) -> subprocess.CompletedProcess:
        command = [sys.executable, str(script), *args, *self.common_args()]
        try:
            return subprocess.run(command, cwd=str(self.project), env=self.child_env(), capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            self.fail(f"`questions.py {' '.join(args[:3])}` 跑了 {TIMEOUT} 秒还没结束")

    def ask_args(self, *extra: str, qid: str = QID, title: str = TITLE, body: str | None = BODY,
                 body_file: Path | None = None) -> list[str]:
        args = ["ask", "--id", qid, "--title", title, "--reply", "choice"]
        if body_file is not None:
            args += ["--body-file", str(body_file)]
        elif body is not None:
            args += ["--body", body]
        for option in OPTIONS:
            args += ["--option", "|".join((option["key"], option["label"], option["detail"]))]
        args += ["--recommended", RECOMMENDED, "--reason", REASON, *extra]
        return args

    def ask(self, *extra: str, script: Path = QUESTIONS, **fields) -> subprocess.CompletedProcess:
        return self.run_questions(*self.ask_args(*extra, **fields), script=script)

    # ---------- 断言 ----------

    def assert_written(self, res: subprocess.CompletedProcess, qid: str = QID, title: str = TITLE) -> dict:
        """题写进了 questions.json，退出码 0；返回写进去的那道题。"""
        self.assertEqual(res.returncode, 0, f"该照常写入、退出码 0{shown(res)}")
        stored = self.stored()
        self.assertIn(qid, stored, f"questions.json 里没有这道题{shown(res)}")
        question = stored[qid]
        self.assertEqual((question["title"], question["status"]), (title, "open"))
        self.assertIn(f"{qid} open", res.stdout.splitlines(), f"写入后该照旧打印「{qid} open」{shown(res)}")
        return question

    def assert_refused_unchanged(self, res: subprocess.CompletedProcess, before: bytes | None,
                                 qid: str = QID) -> None:
        """退出码 2，questions.json 逐字节不变（原来没有就还是没有），也没有报「已写入」。"""
        self.assertEqual(res.returncode, 2, f"该被拦下、退出码 2{shown(res)}")
        if before is None:
            self.assertFalse(self.questions_path.exists(), f"被拦下的题不该让 questions.json 出现{shown(res)}")
        else:
            self.assertEqual(self.questions_path.read_bytes(), before, f"被拦时 questions.json 不能动{shown(res)}")
        self.assertNotIn(f"{qid} open", res.stdout.splitlines(), f"被拦下的题不该报已写入{shown(res)}")

    def assert_one_decision_added(self, before: bytes, *needles: str) -> str:
        """decisions.md 原样保留，后面正好多一行，这一行含 needles 里的每一段；返回这一行。"""
        old = before.decode("utf-8")
        after = self.decisions_path.read_text(encoding="utf-8")
        self.assertTrue(after.startswith(old), f"decisions.md 原有的内容被改了：\n{after}")
        added = after[len(old):]
        new_lines = [line for line in added.splitlines() if line.strip()]
        self.assertEqual(len(new_lines), 1, f"decisions.md 该正好多一行，多出来的是：{added!r}")
        self.assertTrue(added.endswith("\n"), f"新加的一行该以换行结尾：{added!r}")
        if old and not old.endswith("\n"):
            self.assertTrue(added.startswith("\n"), f"原来最后一行没有换行，新的一行该另起一行：{added!r}")
        line = new_lines[0]
        self.assertRegex(line, DECISION_LINE_RE, "这一行该和别的决定同一个写法：`- <日期> <时间> …`")
        for needle in needles:
            self.assertIn(needle, line, "decisions.md 新加的一行里缺了这一段")
        return line

    def assert_no_verdict_recorded(self, res: subprocess.CompletedProcess, decisions_before: bytes) -> str:
        """读者没有结论：打一行 `lay-reader: 没有结论 <原因>`，照常写入，decisions.md 多一行含编号和原因。"""
        reasons = [match.group(1) for match in map(NO_VERDICT_RE.match, output_lines(res)) if match]
        self.assertEqual(len(reasons), 1, f"该正好打一行「{NO_VERDICT} <原因>」{shown(res)}")
        self.assert_written(res)
        self.assert_one_decision_added(decisions_before, QID, reasons[0].strip())
        return reasons[0]


class VerdictTest(LayReaderCase):
    """读者给了结论：没问题就写，三件里有一件答不上就拦。"""

    def test_ok_verdict_writes_the_question(self):
        """验收 1：桩回「能选、没有不懂的词、知道后果」，写入，退出码 0。"""
        self.seed_questions()
        decisions = self.seed_decisions()
        res = self.ask()
        self.assertEqual(len(self.reader_calls()), 1, f"出这道题该问读者一次{shown(res)}")
        question = self.assert_written(res)
        self.assertEqual(question["body"], BODY)
        self.assertEqual(question["options"], list(OPTIONS))
        self.assertEqual((question["recommended"], question["reason"]), (RECOMMENDED, REASON))
        stored = self.stored()
        for seeded in SEEDED_QUESTIONS["questions"]:
            self.assertEqual(stored.get(seeded["id"]), seeded, "原有的题不该变")
        self.assertEqual(self.decisions_path.read_bytes(), decisions, "读者没意见时 decisions.md 不该多出放行的行")

    def test_cannot_choose_refuses_and_leaves_file_untouched(self):
        """验收 2：桩回「不能选」，退出码 2，questions.json 逐字节不变，打出 lay-reader: 行。"""
        before = self.seed_questions()
        self.plan_reply(verdict(can_choose=False, can_choose_reason=WHY_CANNOT_CHOOSE))
        res = self.ask()
        self.assertEqual(len(self.reader_calls()), 1, f"出这道题该问读者一次{shown(res)}")
        self.assert_refused_unchanged(res, before)
        self.assertTrue(any(WHY_CANNOT_CHOOSE in line for line in lay_lines(res)),
                        f"该有一行 lay-reader: 带着读者给的原因{shown(res)}")
        self.assertFalse(any("TALK.md" in line for line in output_lines(res)),
                         f"没有不懂的词时不打进表的提示{shown(res)}")

    def test_unknown_words_refuse_with_hint_to_add_them_to_the_table(self):
        """验收 3：桩回不懂的词，退出码 2，打出那几个词和进表提示。"""
        self.plan_reply(verdict(unknown_words=list(UNKNOWN_WORDS)))
        res = self.ask()
        self.assertEqual(len(self.reader_calls()), 1, f"出这道题该问读者一次{shown(res)}")
        self.assert_refused_unchanged(res, None)
        printed = "\n".join(lay_lines(res))
        for word in UNKNOWN_WORDS:
            self.assertIn(word, printed, f"lay-reader: 行里该有读者不懂的这个词{shown(res)}")
        self.assertTrue(any("TALK.md" in line for line in output_lines(res)),
                        f"该再打一行提示：确实是内部词就加进 TALK.md 的表{shown(res)}")

    def test_unknown_consequence_refuses(self):
        """三件之三：桩回「不知道选错了会怎样」，同样拦下。"""
        before = self.seed_questions()
        self.plan_reply(verdict(knows_consequence=False, consequence_reason=WHY_NO_CONSEQUENCE))
        res = self.ask()
        self.assertEqual(len(self.reader_calls()), 1, f"出这道题该问读者一次{shown(res)}")
        self.assert_refused_unchanged(res, before)
        self.assertTrue(any(WHY_NO_CONSEQUENCE in line for line in lay_lines(res)),
                        f"该有一行 lay-reader: 带着读者给的原因{shown(res)}")

    def test_each_failed_item_gets_its_own_line(self):
        """三件都答不上：每件一行 lay-reader:，各带读者给的原因或词。"""
        self.plan_reply(verdict(can_choose=False, can_choose_reason=WHY_CANNOT_CHOOSE,
                                unknown_words=list(UNKNOWN_WORDS),
                                knows_consequence=False, consequence_reason=WHY_NO_CONSEQUENCE))
        res = self.ask()
        self.assert_refused_unchanged(res, None)
        lines = lay_lines(res)
        found = {}
        for item, needle in (("不能选", WHY_CANNOT_CHOOSE), ("不懂的词", UNKNOWN_WORDS[0]),
                             ("不知道后果", WHY_NO_CONSEQUENCE)):
            hits = [index for index, line in enumerate(lines) if needle in line]
            self.assertTrue(hits, f"「{item}」这一件没有自己的 lay-reader: 行{shown(res)}")
            found[item] = hits[0]
        self.assertEqual(len(set(found.values())), 3, f"三件该各占一行，不挤在一行里{shown(res)}")
        self.assertIn(UNKNOWN_WORDS[1], "\n".join(lines), f"读者不懂的词要都打出来{shown(res)}")

    def test_overwriting_an_existing_id_also_goes_through_the_reader(self):
        """覆盖已有编号的题同样要过读者：读者说不行，原来那道题一个字不动。"""
        before = self.seed_questions()
        self.plan_reply(verdict(can_choose=False, can_choose_reason=WHY_CANNOT_CHOOSE))
        res = self.ask(qid="q-open-hours", title="是否把周六的开放时间延长到晚上七点")
        self.assertEqual(len(self.reader_calls()), 1, f"覆盖已有的题也该问读者一次{shown(res)}")
        self.assert_refused_unchanged(res, before, qid="q-open-hours")
        self.assertTrue(any(WHY_CANNOT_CHOOSE in line for line in lay_lines(res)),
                        f"该有一行 lay-reader: 带着读者给的原因{shown(res)}")

    def test_only_ask_calls_the_reader(self):
        """`answer`、`withdraw`、`stamp`、`list` 不调读者：出一道题调一次，之后这四个命令都不再调。"""
        self.seed_questions()
        res = self.ask()
        self.assert_written(res)
        self.assertEqual(len(self.reader_calls()), 1, f"出这道题该问读者一次{shown(res)}")
        for args in (("list", "--all"),
                     ("stamp",),
                     ("answer", "--id", QID, "--answer", OPTIONS[0]["label"]),
                     ("withdraw", "--id", "q-open-hours")):
            with self.subTest(command=args[0]):
                done = self.run_questions(*args)
                self.assertEqual(done.returncode, 0, f"`{args[0]}` 该照常成功{shown(done)}")
                self.assertEqual(len(self.reader_calls()), 1, f"`{args[0]}` 不该调读者{shown(done)}")


class NoVerdictTest(LayReaderCase):
    """读者跑不起来是机器上的问题，不是题目的问题：打一行「没有结论」，照写，自动记一行。"""

    def test_broken_json_still_writes_and_records(self):
        """验收 4（回坏的 JSON）。"""
        self.seed_questions()
        decisions = self.seed_decisions()
        self.plan(stdout='{"can_choose": true, "unknown_words": [')
        res = self.ask()
        self.assertEqual(len(self.reader_calls()), 1, f"出这道题该问读者一次{shown(res)}")
        self.assert_no_verdict_recorded(res, decisions)

    def test_missing_command_still_writes_and_records(self):
        """验收 4（命令不存在）。"""
        self.seed_questions()
        decisions = self.seed_decisions()
        self.reader_bin = self.reader_dir / "no-such-reader"
        res = self.ask()
        self.assert_no_verdict_recorded(res, decisions)
        self.assertEqual(self.reader_calls(), [], "这一条里读者的命令并不存在，桩不该被调到")

    def test_timeout_still_writes_and_records(self):
        """验收 4（超时）：读者到 60 秒还没回，按没有结论办；桩被结束掉，不接着等它。"""
        self.seed_questions()
        decisions = self.seed_decisions()
        self.plan(sleep=SLEEPY_READER_SECONDS, stdout=json.dumps(verdict(), ensure_ascii=False) + "\n")
        limits: list[float] = []
        reader = str(self.reader)
        # 真的 Popen 类：tests/__init__.py 的守卫可能把 subprocess.Popen 换成了一层包装，所以起一个什么都不做的
        # 子进程，看它是什么类，补丁打在这个类上。
        probe = subprocess.Popen([sys.executable, "-c", ""])
        probe.wait()
        popen_class = type(probe)
        real_communicate = popen_class.communicate

        def communicate(process, input=None, timeout=None):
            args = process.args
            words = [args] if isinstance(args, (str, bytes, os.PathLike)) else list(args)
            if timeout is not None and any(reader in os.fsdecode(word) for word in words):
                limits.append(timeout)
                raise subprocess.TimeoutExpired(args, timeout)
            return real_communicate(process, input=input, timeout=timeout)

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, self.child_env(), clear=True), \
                mock.patch.object(popen_class, "communicate", communicate), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = questions.main([*self.ask_args(), *self.common_args()])
            except SystemExit as stop:
                code = stop.code
        res = subprocess.CompletedProcess(["questions.py", "ask"], code, out.getvalue(), err.getvalue())
        self.assertTrue(limits, f"读者没有被带着时限调起来{shown(res)}")
        self.assertEqual(set(limits), {READER_LIMIT_SECONDS}, "读者的时限该是 60 秒")
        self.assert_no_verdict_recorded(res, decisions)

    def test_reply_without_the_three_answers_still_writes_and_records(self):
        """回的是 JSON、但不是那三件：同样是没有结论。"""
        self.seed_questions()
        decisions = self.seed_decisions()
        self.plan(stdout=json.dumps({"answer": "可以", "confidence": 0.9}, ensure_ascii=False) + "\n")
        res = self.ask()
        self.assertEqual(len(self.reader_calls()), 1, f"出这道题该问读者一次{shown(res)}")
        self.assert_no_verdict_recorded(res, decisions)

    def test_failed_run_without_a_reply_still_writes_and_records(self):
        """读者自己报错退出、什么都没回（比如这台机器没登录）：同样是没有结论。"""
        self.seed_questions()
        decisions = self.seed_decisions()
        self.plan(stderr="reader: not logged in on this machine\n", exit=1)
        res = self.ask()
        self.assertEqual(len(self.reader_calls()), 1, f"出这道题该问读者一次{shown(res)}")
        self.assert_no_verdict_recorded(res, decisions)


class ReaderCallTest(LayReaderCase):
    """读者是怎么被调起来的：什么参数、在哪个目录、收到什么。"""

    def one_call(self) -> dict:
        res = self.ask()
        calls = self.reader_calls()
        self.assertEqual(len(calls), 1, f"出这道题该问读者一次{shown(res)}")
        self.assert_written(res)
        return calls[0]

    def test_command_line_gives_no_other_context(self):
        """验收 5（启动参数）：五个不给上下文的开关都在，模型是 roles.json 里 haiku 的那个。"""
        argv = self.one_call()["argv"]
        self.assertTrue("-p" in argv or "--print" in argv, f"该用 -p 一问一答：{argv}")
        self.assertEqual(flag_values(argv, "--setting-sources"), [""], f'该带 --setting-sources ""：{argv}')
        self.assertEqual(flag_values(argv, "--tools"), [""], f'该带 --tools ""：{argv}')
        for flag in ("--strict-mcp-config", "--disable-slash-commands", "--no-session-persistence"):
            self.assertIn(flag, argv, f"该带 {flag}：{argv}")
        self.assertEqual(flag_values(argv, "--model"), [haiku_model(ROLES_TABLE)],
                         f"模型该是 roles.json 里 haiku 那一项的：{argv}")
        self.assertNotIn("--bare", argv, "不用 --bare：它不读登录凭据")
        self.assertEqual(flag_values(argv, "--add-dir"), [], "不给读者加任何目录")
        self.assertFalse(any(TITLE in word for word in argv), "题目该从标准输入送，不放在启动参数里")

    def test_runs_in_a_new_empty_directory_that_is_removed_afterwards(self):
        """验收 5（工作目录）：新建的空目录，不是仓库、协作目录或调用者的当前目录，跑完已删掉。"""
        call = self.one_call()
        where = Path(call["cwd"])
        self.assertEqual(call["listing"], [], f"读者启动时目录里该什么都没有：{where}")
        for place, what in ((REPO_ROOT, "被测的仓库"), (self.project, "调用者的当前目录"),
                            (self.coord, "协作目录")):
            self.assertFalse(same_or_inside(where, place), f"读者的工作目录不该在{what}里：{where}")
        self.assertFalse(where.exists(), f"读者跑完，它的工作目录该已经删掉：{where}")

    def test_input_is_only_title_body_and_options(self):
        """验收 9：桩收到的输入只有题目、正文、选项，不含协作目录路径和单号。"""
        text = self.one_call()["stdin"]
        self.assertIn(TITLE, text, "读者该收到题目")
        for line in BODY_LINES:
            self.assertIn(line, text, "读者该收到正文")
        for option in OPTIONS:
            self.assertIn(option["label"], text, "读者该收到每个选项的文字")
            self.assertIn(option["detail"], text, "读者该收到每个选项的说明")
        for secret, what in ((str(self.coord), "协作目录路径"), (str(self.project), "调用者的当前目录"),
                             (str(REPO_ROOT), "仓库路径"), (QID, "出题编号"), (LEAD_NAME, "领队的名字"),
                             (LEAD_PANE, "领队的窗格"), (REASON, "推荐理由")):
            self.assertNotIn(secret, text, f"读者不该收到{what}")
        self.assertIsNone(re.search(r"#\d+", text), "读者收到的输入里不该有单号")


class OverrideTest(LayReaderCase):
    """领队判断读者错了：带 --lay-override 照写，理由留记录；本地检查照旧挡着。"""

    def test_override_writes_and_records_the_reason(self):
        """验收 6：加 --lay-override "<理由>"，写入，decisions.md 多一行含这个理由。"""
        self.seed_questions()
        decisions = self.seed_decisions(SEEDED_DECISIONS.rstrip("\n"))
        self.plan_reply(verdict(can_choose=False, can_choose_reason=WHY_CANNOT_CHOOSE))
        res = self.ask("--lay-override", OVERRIDE_REASON)
        self.assert_written(res)
        self.assert_one_decision_added(decisions, QID, OVERRIDE_REASON)

    def test_override_does_not_skip_local_checks(self):
        """不变式 1：题目里有表里的词，带了 --lay-override 也照样被本地检查拦下。"""
        before = self.seed_questions()
        decisions = self.seed_decisions()
        res = self.ask("--lay-override", OVERRIDE_REASON, title="是否给旧借书卡加一层垫片")
        self.assert_refused_unchanged(res, before)
        self.assertIn("含内部词「垫片」", res.stderr, f"该是本地检查拦下的，报出那个词{shown(res)}")
        self.assertEqual(self.reader_calls(), [], "本地检查没过，不调读者")
        self.assertEqual(self.decisions_path.read_bytes(), decisions, "题没写成，decisions.md 不该多出放行的行")


class LocalWordCheckTest(LayReaderCase):
    """踩过的词由程序拦：新加的 7 个词进表，正文也过这道检查，而且排在读者前面。"""

    def test_body_goes_through_the_record_check_before_the_reader(self):
        """验收 7：正文含表里的词（例如「润色」），退出码 2，且不调读者。单号也一样拦。"""
        before = self.seed_questions()
        body_file = self.tmp / "body.md"
        body_file.write_text("借书须知已经写好初稿，还差请人做一遍润色。\n", encoding="utf-8")
        rows = (
            ("--body 里有表里原有的词", {"body": "旧的借书卡先用一层垫片顶着，等新卡印好再换。"}, "含内部词「垫片」"),
            ("--body-file 里有新进表的词", {"body_file": body_file}, "含内部词「润色」"),
            ("--body 里有单号", {"body": "这件事和 #57 是同一回事，定了以后一起办。"}, "#57"),
        )
        for name, fields, expected in rows:
            with self.subTest(name):
                res = self.ask(**fields)
                self.assert_refused_unchanged(res, before)
                self.assertIn(expected, res.stderr, f"该报出正文里被拦下的地方{shown(res)}")
                self.assertEqual(self.reader_calls(), [], f"本地检查没过，不调读者{shown(res)}")

    def test_each_new_word_is_refused_in_a_title(self):
        """验收 8：新加的 7 个词，每词一行，放在题目里都被拦下，并给出换成什么说法。"""
        for number, (word, title) in enumerate(NEW_WORD_TITLES, start=1):
            with self.subTest(word):
                res = self.ask(qid=f"q-word-{number}", title=title)
                self.assertEqual(res.returncode, 2, f"题目里有「{word}」该被拦下{shown(res)}")
                self.assertIn(f"含内部词「{word}」，请换用：", res.stderr,
                              f"该报出这个词和换成什么说法（表的右列不能空）{shown(res)}")
                self.assertFalse(self.questions_path.exists(), "被拦下的题不该让 questions.json 出现")
                self.assertEqual(self.reader_calls(), [], f"本地检查没过，不调读者{shown(res)}")
        with self.subTest("保持：单独的「名单」不进表"):
            res = self.ask(qid="q-late-list", title=PLAIN_LIST_TITLE)
            self.assert_written(res, qid="q-late-list", title=PLAIN_LIST_TITLE)


class SingleSourceTest(LayReaderCase):
    """不变式 2、3：内部词表只在 TALK.md 一处，模型名只在 roles.json 一处。跑的是拷贝，里面的表换过。"""

    def test_body_check_reads_the_table_in_talk_md(self):
        """不变式 2：往拷贝的表里加一个编出来的词，正文里用到它就被拦下。"""
        script = self.copy_skill()
        (self.skill_copy / "TALK.md").write_text(MADE_UP_TALK, encoding="utf-8")
        res = self.ask(script=script, body="还书的人把回廊签撕下来放进箱子里就行。")
        self.assert_refused_unchanged(res, None)
        self.assertIn("含内部词「回廊签」", res.stderr, f"该按拷贝里的表拦下{shown(res)}")
        self.assertEqual(self.reader_calls(), [], f"本地检查没过，不调读者{shown(res)}")

    def test_program_keeps_no_copy_of_the_word_table(self):
        """不变式 2：拷贝的表里没有「润色」，带这个词的题就不被本地检查拦，照常交给读者、写入。"""
        script = self.copy_skill()
        (self.skill_copy / "TALK.md").write_text(MADE_UP_TALK, encoding="utf-8")
        title = dict(NEW_WORD_TITLES)["润色"]
        res = self.ask(script=script, title=title)
        self.assertEqual(len(self.reader_calls()), 1, f"表里没有的词不归本地检查管，该交给读者一次{shown(res)}")
        self.assert_written(res, title=title)

    def test_model_follows_roles_json(self):
        """不变式 3：把拷贝的 roles.json 里 haiku 的模型换掉，读者就按新的那个起。"""
        script = self.copy_skill()
        table_path = self.skill_copy / "roles.json"
        table = json.loads(table_path.read_text(encoding="utf-8"))
        args = table["agents"]["haiku"]["args"]
        args[args.index("--model") + 1] = MADE_UP_MODEL
        table_path.write_text(json.dumps(table, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        res = self.ask(script=script)
        calls = self.reader_calls()
        self.assertEqual(len(calls), 1, f"出这道题该问读者一次{shown(res)}")
        self.assertEqual(flag_values(calls[0]["argv"], "--model"), [MADE_UP_MODEL],
                         "模型名只在 roles.json 一处，脚本里不另写")
        self.assert_written(res)


if __name__ == "__main__":
    unittest.main()
