"""冷读过的答复没发出去要记下来、报出来（#42）：`owed.py` 的子命令和销账的规矩，外加这张单五份测试共用的夹具。

领队给交办人的答复先写成草稿、跑冷读、再发出。冷读通过到发出之间以前没有任何记录，写好的答复会一直躺在文件里。
这张单让 `coldread.py --file` 在结果是 `coldread: ok` 时把草稿记进协作目录的 `owed-replies.json`，
`wake.py`、`seat.py mine`、`ledger.py` 把还没发的报出来，`owed.py` 管 `list`、`sent`、`drop` 三个子命令。

五份测试都只从命令行跑真的脚本，不引入 `owed` 模块，也不规定 `owed-replies.json` 里的字段名。
能注入的三样东西（验收第九条），实现照这里的写法接：

- 当前时间：环境变量 `LEAD_OWED_NOW`，ISO 8601、带时区（例 `2026-11-20T09:00:00+00:00`）。设了它，
  冷读记下的时间、判断「过了几分钟」用的现在，都取它；没设才取真实时间。
- 会话号：取法同 `seat.py` 的 `extract_session_value`，即 `herdr agent get $HERDR_PANE_ID` 里的 `agent_session`。
  测试在 PATH 最前面放一个假的 `herdr`，本机真的 `herdr` 用不到；另一个来源是协作目录 `seat.json` 的 `agent_session`。
- Claude 配置目录：环境变量 `CLAUDE_CONFIG_DIR`，会话记录在它下面的 `projects/*/<会话号>.jsonl`。

脚本都在一个临时仓库里跑（协作目录是它的 `.scratch/coord`），`gh` 也是假的（一律失败、记下调用）；
草稿、会话记录、`seat.json` 都由程序生成。子进程的环境从零拼，调用者有没有 `HERDR_*` 变量都一样。

标着「保持」的断言今天就是通过的；其余的今天不通过，等实现。
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "skills" / "lead" / "scripts"

# 上限放宽：结论不取决于机器快慢。
TIMEOUT = 300
# 注入当前时间的环境变量（见文件头）。
NOW_ENV = "LEAD_OWED_NOW"
OWED_FILE = "owed-replies.json"

# 冷读那一刻。所有时间都从它算，和真实时间无关。
T0 = datetime(2026, 11, 20, 9, 0, 0, tzinfo=timezone.utc)

# 两份冷读能过的草稿（今天的 coldread.py 对它们都打 `coldread: ok`），和一份有提醒的。
BORROW_NAME = "reply-borrow-page.md"
BORROW_TEXT = (
    "借书页空白的问题已经修好，今天下午合入了主分支。\n"
    "\n"
    "还书提醒还在等另一个人复核，明天上午十点前给您结果。\n"
)
LIMIT_NAME = "reply-loan-limit.md"
LIMIT_TEXT = (
    "每人一次最多借三本的设置已经生效，今天起新借的书都按这个数算。\n"
    "\n"
    "有一件事要您定：逾期提醒是否改成每天一次，我建议改。\n"
)
REMINDER_NAME = "reply-reminder.md"
REMINDER_TEXT = (
    "#12 卡在复核阶段，等检查通过就合入。\n"
    "\n"
    "您先看结论？还要我再补什么？\n"
)
# 今天的 coldread.py 对 REMINDER_TEXT 打的两行，逐字。
REMINDER_OUTPUT = (
    "coldread: 3 拿单号开头：「#12 卡在复核阶段，等检查通过就合入。」\n"
    "coldread: 2 第 2 段有 2 个问号（超过 1 个），建议一次只问一件事\n"
)

# 协作目录里原有的两个文件，各两行。
DECISIONS_TEXT = (
    "- 2026-11-19 16:20 UTC 借书页空白：直接修，不走完整修法。\n"
    "- 2026-11-20 08:40 UTC 还书提醒先等复核，不催。\n"
)
HANDOFF_TEXT = (
    "正在想：还书提醒的复核什么时候能回来。\n"
    "下一步：复核一过就合入，再告诉交办人。\n"
)

HERDR_STUB = r'''
import json
import sys

state_file, log_file, args = sys.argv[1], sys.argv[2], sys.argv[3:]
with open(log_file, "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"tool": "herdr", "args": args}, ensure_ascii=False) + "\n")
with open(state_file, encoding="utf-8") as handle:
    state = json.load(handle)
if state.get("down"):
    sys.stderr.write("herdr: cannot reach the server\n")
    sys.exit(1)
if args[:2] == ["agent", "get"]:
    agent = state.get("agents", {}).get(args[2] if len(args) > 2 else "")
    if agent is None:
        print(json.dumps({"error": {"code": "agent_not_found", "message": "agent not found"}}))
        sys.exit(1)
    print(json.dumps({"id": "cli", "result": {"agent": agent}}))
    sys.exit(0)
if args[:2] == ["api", "snapshot"]:
    agents = list(state.get("agents", {}).values())
    print(json.dumps({"id": "cli", "result": {"snapshot": {"agents": agents, "panes": [], "tabs": [], "workspaces": []}}}))
    sys.exit(0)
print(json.dumps({"id": "cli", "result": {"agents": [], "tabs": [], "panes": []}}))
'''

GH_STUB = r'''
import json
import sys

log_file, args = sys.argv[1], sys.argv[2:]
sent = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read()
with open(log_file, "a", encoding="utf-8") as handle:
    handle.write(json.dumps({"tool": "gh", "args": args, "stdin": sent}, ensure_ascii=False) + "\n")
sys.stderr.write("gh: no network in tests\n")
sys.exit(1)
'''


def minutes(count):
    return timedelta(minutes=count)


def iso(moment):
    """`LEAD_OWED_NOW` 的写法。"""
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def session_id(number):
    """程序生成的会话号，样子同 Claude 的会话号（一个 UUID）。"""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"https://example.com/lead-session/{number}"))


SESSION_A = session_id(1)
SESSION_B = session_id(2)


def path_without_shims():
    """当前 PATH 去掉各份技能副本的外壳目录：测试不经过本机已安装的那份。"""
    return [directory for directory in os.environ.get("PATH", "").split(os.pathsep)
            if directory and not os.path.exists(os.path.join(directory, os.pardir, "gh_guard.py"))]


def tool_dirs():
    """子进程 PATH 里假命令目录后面的部分：只有 git、sh、ps、python 所在的目录。"""
    search = os.pathsep.join(path_without_shims())
    found = []
    for tool in ("git", "sh", "ps"):
        hit = shutil.which(tool, path=search)
        if hit and os.path.dirname(hit) not in found:
            found.append(os.path.dirname(hit))
    for directory in ("/usr/bin", "/bin", os.path.dirname(sys.executable)):
        if directory and os.path.isdir(directory) and directory not in found:
            found.append(directory)
    return found


def owed_line(name, ago):
    """`wake.py` 和 `seat.py mine` 报一条欠着的答复时打的那一行（单子「要做的事」第 4 条）。"""
    return f"owed: 欠 Owner 一条答复 {name}（{ago} 分钟前冷读过）"


def owed_lines(lines):
    return [line for line in lines if line.startswith("owed:")]


# ---------- 会话记录里的一条条记录 ----------


def stamp(moment):
    """会话记录里时间戳的写法。"""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def text(value):
    """正文文字块。"""
    return {"type": "text", "text": value}


def tool_use(name, **tool_input):
    """工具调用块：入参里可以带着草稿内容。"""
    tool_id = "toolu_" + uuid.uuid5(uuid.NAMESPACE_URL, name + json.dumps(tool_input, sort_keys=True)).hex[:24]
    return {"type": "tool_use", "id": tool_id, "name": name, "input": tool_input}


def tool_result(block, content):
    """工具结果块：在用户那一侧的消息里。"""
    return {"type": "tool_result", "tool_use_id": block["id"], "content": content}


def lead_says(at, *blocks):
    """一条助手消息。"""
    return {"type": "assistant", "timestamp": stamp(at),
            "message": {"type": "message", "role": "assistant", "model": "claude-example", "content": list(blocks)}}


def owner_says(at, content):
    """一条用户消息：content 是一段话，或者一组块。"""
    return {"type": "user", "timestamp": stamp(at), "message": {"role": "user", "content": content}}


def before_cold_read(draft, draft_text):
    """冷读之前会话里已有的几条：交办人问话、领队写草稿、跑冷读。写草稿那次工具调用带着草稿全文。"""
    write = tool_use("Write", file_path=str(draft), content=draft_text)
    check = tool_use("Bash", command=f"python3 coldread.py --file {shlex.quote(str(draft))}")
    return [
        owner_says(T0 - minutes(6), "借书页空白的问题修好了吗？"),
        lead_says(T0 - minutes(5), text("我先把答复写成草稿，再跑一遍冷读。"), write),
        owner_says(T0 - minutes(5), [tool_result(write, f"File created successfully at: {draft}")]),
        lead_says(T0 - minutes(1), check),
        owner_says(T0, [tool_result(check, "coldread: ok")]),
    ]


class OwedCase(unittest.TestCase):
    """一个临时项目：主检出、协作目录、假的 `herdr` 和 `gh`、Claude 配置目录、草稿目录。本身没有用例。"""

    maxDiff = None
    PREFIX = "sf"
    PANE = "w1:p1"

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-owed-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "storefront"
        self.coord = self.repo / ".scratch" / "coord"
        self.coord.mkdir(parents=True)
        self.replies = self.repo / ".scratch" / "replies"
        self.replies.mkdir()
        self.home = self.tmp / "home"
        self.home.mkdir()
        # Claude 配置目录先不建：要有会话记录的用例自己写进去。
        self.config = self.tmp / "claude-config"
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.calls = self.tmp / "calls.jsonl"
        self.calls.write_text("", encoding="utf-8")
        self.herdr_state = self.tmp / "herdr-state.json"
        (self.bin / "herdr.py").write_text(HERDR_STUB, encoding="utf-8")
        (self.bin / "gh.py").write_text(GH_STUB, encoding="utf-8")
        # wake.py 的额度那一段要跑一个脚本，这里给一个什么都不做的。
        (self.bin / "pool.py").write_text("import sys\nsys.exit(0)\n", encoding="utf-8")
        python = shlex.quote(sys.executable)
        self.write_executable(self.bin / "herdr", "\n".join([
            "#!/bin/sh",
            f'exec {python} -I {shlex.quote(str(self.bin / "herdr.py"))} '
            f'{shlex.quote(str(self.herdr_state))} {shlex.quote(str(self.calls))} "$@"',
            "",
        ]))
        self.write_executable(self.bin / "gh", "\n".join([
            "#!/bin/sh",
            f'exec {python} -I {shlex.quote(str(self.bin / "gh.py"))} {shlex.quote(str(self.calls))} "$@"',
            "",
        ]))
        self.write_executable(self.bin / "hc", "\n".join([
            "#!/bin/sh",
            'echo \'{"error":{"kind":"server_not_running","message":"hc is unavailable"}}\' >&2',
            "exit 127",
            "",
        ]))
        self.herdr(SESSION_A)
        git = shutil.which("git", path=os.pathsep.join(tool_dirs()))
        if git is None:
            self.fail("PATH 里没有 git，测试建不了仓库")
        done = subprocess.run([git, "init", "-q", "-b", "main"], cwd=self.repo, env=self.env(),
                              capture_output=True, text=True, timeout=TIMEOUT)
        if done.returncode != 0:
            self.fail(f"测试自己的 git init 失败：{done.stderr.strip()}")

    # ---------- 夹具 ----------

    @staticmethod
    def write_executable(path, content):
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)

    def herdr(self, session, down=False):
        """假的 `herdr` 接下来怎么答：领队窗格的会话号是 session（None 表示没有会话号）；down 时一律失败。"""
        agent = {"name": "lead-storefront", "pane_id": self.PANE, "workspace_id": "w1", "cwd": str(self.repo),
                 "agent": "claude",
                 "agent_session": None if session is None else {"value": session}}
        state = {"down": down, "agents": {self.PANE: agent}}
        self.herdr_state.write_text(json.dumps(state, indent=2), encoding="utf-8")

    def seat(self, session, pane=None):
        """协作目录的 seat.json，样子同 `seat.py claim` 写的。"""
        doc = {"pane_id": pane or self.PANE, "workspace_id": "w1", "agent_session": session,
               "claimed_at": iso(T0 - minutes(60))}
        (self.coord / "seat.json").write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")

    def draft(self, name, content):
        path = self.replies / name
        path.write_text(content, encoding="utf-8")
        return path

    def transcript(self, session, records):
        """把一份会话记录写到 <配置目录>/projects/<项目>/<会话号>.jsonl，每条补上会话记录里常见的字段。"""
        folder = self.config / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(self.repo))
        folder.mkdir(parents=True, exist_ok=True)
        previous = None
        lines = []
        for index, record in enumerate(records):
            current = str(uuid.uuid5(uuid.NAMESPACE_URL, f"https://example.com/{session}/{index}"))
            lines.append(json.dumps({"parentUuid": previous, "isSidechain": False, "userType": "external",
                                     "cwd": str(self.repo), "sessionId": session, "version": "2.0.0",
                                     "uuid": current, **record}, ensure_ascii=False))
            previous = current
        path = folder / f"{session}.jsonl"
        path.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
        return path

    def tree(self, directory):
        """目录里每个文件的内容和修改时间。"""
        found = {}
        for parent, _dirs, names in os.walk(directory):
            for name in names:
                path = Path(parent) / name
                found[path.relative_to(directory).as_posix()] = (path.read_bytes(), path.stat().st_mtime_ns)
        return found

    # ---------- 跑脚本 ----------

    def env(self, now=None, pane=""):
        """子进程的环境，从零拼：不带调用者的 HERDR_*、LEAD_*，也不带钩子里的 GIT_*。pane 为 None 时不设 HERDR_PANE_ID。"""
        env = {
            "PATH": os.pathsep.join([str(self.bin), *tool_dirs()]),
            "HOME": str(self.home),
            "TZ": "UTC",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
            "CLAUDE_CONFIG_DIR": str(self.config),
            "HERDR_WORKSPACE_ID": "w1",
            "LEAD_POOL_SCRIPT": str(self.bin / "pool.py"),
            "ACCOUNT_POOL_STATE_DIR": str(self.home / "account-pool"),
        }
        if os.environ.get("TMPDIR"):
            env["TMPDIR"] = os.environ["TMPDIR"]
        if pane is not None:
            env["HERDR_PANE_ID"] = pane or self.PANE
        if now is not None:
            env[NOW_ENV] = iso(now)
        return env

    def script(self, name, *args, now=None, pane="", stdin=None):
        """在临时仓库里跑 skills/lead/scripts 下的一个脚本。"""
        feed = {"stdin": subprocess.DEVNULL} if stdin is None else {"input": stdin}
        return subprocess.run([sys.executable, str(SCRIPTS / name), *[str(arg) for arg in args]],
                              cwd=self.repo, env=self.env(now, pane), capture_output=True, text=True,
                              encoding="utf-8", timeout=TIMEOUT, **feed)

    def shown(self, result):
        """断言失败时带上的输出；临时目录和检出的绝对路径换成记号。"""
        report = f"\n退出码：{result.returncode}\n标准输出：\n{result.stdout}\n标准错误：\n{result.stderr}"
        return report.replace(str(self.tmp), "<临时目录>").replace(str(ROOT), "<检出>")

    def cold_read(self, draft, at, pane=""):
        """对一份草稿跑 `coldread.py --file`，并确认它是冷读通过的（保持：今天就是这个输出）。"""
        result = self.script("coldread.py", "--file", draft, now=at, pane=pane)
        self.assertEqual((result.returncode, result.stdout), (0, "coldread: ok\n"),
                         f"夹具里的草稿 {draft.name} 应当冷读通过{self.shown(result)}")
        return result

    def two_owed(self):
        """两份草稿都冷读通过：借书页那份记在 T0，借书上限那份记在 T0 之后 7 分钟。"""
        borrow = self.draft(BORROW_NAME, BORROW_TEXT)
        limit = self.draft(LIMIT_NAME, LIMIT_TEXT)
        self.cold_read(borrow, T0)
        self.cold_read(limit, T0 + minutes(7))
        return borrow, limit

    def owed(self, *args, now):
        return self.script("owed.py", *args, now=now)

    def listed(self, now):
        """`owed.py list` 打印的全部文字。"""
        result = self.owed("list", now=now)
        self.assertNotIn("Traceback", result.stderr, f"owed.py list 不该崩{self.shown(result)}")
        return result.stdout

    def wake(self, now, pane=""):
        """跑一次 `wake.py`，返回它打印的每一行。"""
        result = self.script("wake.py", "--prefix", self.PREFIX, "--coord-dir", self.coord, now=now, pane=pane)
        self.assertEqual(result.returncode, 0, f"wake.py 应当照常跑完{self.shown(result)}")
        self.assertNotIn("Traceback", result.stderr, f"wake.py 不该崩{self.shown(result)}")
        return result.stdout.splitlines()

    def mine(self, now, pane=""):
        return self.script("seat.py", "mine", now=now, pane=pane)

    def ledger(self, now):
        """跑一次 `ledger.py`（全貌总览），返回它打印的每一行。"""
        result = self.script("ledger.py", "--coord-dir", self.coord, now=now)
        self.assertEqual((result.returncode, result.stderr), (0, ""), f"ledger.py 应当照常跑完{self.shown(result)}")
        return result.stdout.splitlines()

    def calls_made(self):
        """假的 `herdr` 和 `gh` 记下的每次调用。"""
        return [json.loads(line) for line in self.calls.read_text(encoding="utf-8").splitlines() if line.strip()]


class OwedCommandTest(OwedCase):
    """`owed.py` 的 `list`、`sent`、`drop`（验收第七条）。"""

    def test_sent_settles_the_draft_it_names_and_leaves_the_other(self):
        """验收：`sent <草稿>` 销账。销掉的那份 `list` 不再列、`wake.py` 不再报；另一份照旧欠着。"""
        borrow, limit = self.two_owed()
        at = T0 + minutes(10)
        before = self.listed(at)
        self.assertIn(BORROW_NAME, before, "冷读通过的两份草稿，`owed.py list` 都要列出来")
        self.assertIn(LIMIT_NAME, before, "冷读通过的两份草稿，`owed.py list` 都要列出来")

        done = self.owed("sent", borrow, now=at)
        self.assertEqual(done.returncode, 0, f"`owed.py sent` 应当成功{self.shown(done)}")
        after = self.listed(at)
        self.assertNotIn(BORROW_NAME, after, "`sent` 销掉的那份不该还在 `owed.py list` 里")
        self.assertIn(LIMIT_NAME, after, "没销的那份还欠着")
        self.assertEqual(owed_lines(self.wake(at)), [owed_line(LIMIT_NAME, 3)],
                         "`wake.py` 只报还欠着的那一份")

    def test_drop_settles_and_appends_the_reason_to_decisions(self):
        """验收：`drop <草稿> --why "<理由>"` 销账，并在 decisions.md 追加一行，原有的行不动。"""
        decisions = self.coord / "decisions.md"
        decisions.write_text(DECISIONS_TEXT, encoding="utf-8")
        borrow, limit = self.two_owed()
        at = T0 + minutes(10)
        why = "交办人已在电话里问到结果，这份不用再发"

        done = self.owed("drop", limit, "--why", why, now=at)
        self.assertEqual(done.returncode, 0, f"`owed.py drop` 应当成功{self.shown(done)}")
        after = self.listed(at)
        self.assertNotIn(LIMIT_NAME, after, "`drop` 掉的那份不该还在 `owed.py list` 里")
        self.assertIn(BORROW_NAME, after, "没销的那份还欠着")
        self.assertEqual(owed_lines(self.wake(at)), [owed_line(BORROW_NAME, 10)],
                         "`wake.py` 只报还欠着的那一份")

        written = decisions.read_text(encoding="utf-8")
        self.assertTrue(written.startswith(DECISIONS_TEXT), "decisions.md 原有的行不许动")
        added = written[len(DECISIONS_TEXT):]
        self.assertEqual(len(added.splitlines()), 1, f"decisions.md 只追加一行，实际追加了：{added!r}")
        self.assertTrue(added.endswith("\n"), "追加的那一行要以换行结束")
        self.assertIn(why, added, "追加的那一行里要有 --why 给的理由")
        # decisions.md 里每条决定都是 `- ` 开头的一行，ledger.py 的「最近的决定」只认这种行。
        self.assertTrue(added.startswith("- "), f"追加的那一行要和 decisions.md 里别的决定一样以 `- ` 开头：{added!r}")


class SettleRuleTest(OwedCase):
    """什么算「发出去了」（单子「要做的事」第 3 条）：记下之后，领队的会话记录里有一条助手消息，正文文字块含草稿开头。"""

    def test_reply_in_the_session_recorded_at_cold_read_settles(self):
        """两个会话号都查，其一：冷读那一刻记下的会话号。seat.json 这时已换成别的会话，也要销账。"""
        borrow = self.draft(BORROW_NAME, BORROW_TEXT)
        self.cold_read(borrow, T0)
        at = T0 + minutes(5)
        self.assertIn(BORROW_NAME, self.listed(at), "冷读通过、还没发的草稿要在 `owed.py list` 里")

        records = before_cold_read(borrow, BORROW_TEXT)
        self.transcript(SESSION_A, [*records, lead_says(T0 + minutes(1), text(BORROW_TEXT))])
        self.transcript(SESSION_B, [owner_says(T0 + minutes(2), "先接着看还书提醒。")])
        self.seat(SESSION_B)
        # 查的时候问不到 herdr：会话号只能来自记录本身。
        self.herdr(None, down=True)
        self.assertNotIn(BORROW_NAME, self.listed(at),
                         "记下的那个会话里，冷读之后有一条助手消息的正文含草稿开头：这条该销掉")

    def test_reply_in_the_session_now_in_seat_json_settles(self):
        """两个会话号都查，其二：seat.json 现在的会话号。冷读之后换了会话（压缩或接手），答复是在新会话里发的。"""
        borrow = self.draft(BORROW_NAME, BORROW_TEXT)
        self.cold_read(borrow, T0)
        at = T0 + minutes(5)
        self.assertIn(BORROW_NAME, self.listed(at), "冷读通过、还没发的草稿要在 `owed.py list` 里")

        self.transcript(SESSION_A, before_cold_read(borrow, BORROW_TEXT))
        self.transcript(SESSION_B, [
            owner_says(T0 + minutes(2), "借书页那件事到底怎么样了？"),
            lead_says(T0 + minutes(3), text(BORROW_TEXT)),
        ])
        self.seat(SESSION_B)
        # 查的时候问不到 herdr：新会话号只能来自 seat.json。
        self.herdr(None, down=True)
        self.assertNotIn(BORROW_NAME, self.listed(at),
                         "seat.json 现在那个会话里，冷读之后有一条助手消息的正文含草稿开头：这条该销掉")

    def test_reply_text_from_before_the_cold_read_does_not_settle(self):
        """「记下之后」才算：同样的话在冷读之前说过一遍，不算这次发出去了。"""
        borrow = self.draft(BORROW_NAME, BORROW_TEXT)
        self.cold_read(borrow, T0)
        self.seat(SESSION_A)
        self.transcript(SESSION_A, [
            owner_says(T0 - minutes(40), "借书页空白的问题修好了吗？"),
            lead_says(T0 - minutes(30), text(BORROW_TEXT)),
            *before_cold_read(borrow, BORROW_TEXT),
        ])
        at = T0 + minutes(5)
        self.assertIn(BORROW_NAME, self.listed(at), "冷读之前说过的话不算发出：这条还欠着")
        self.assertEqual(owed_lines(self.wake(at)), [owed_line(BORROW_NAME, 5)],
                         "冷读之前说过的话不算发出：`wake.py` 照报")


class LocalOnlyTest(OwedCase):
    """不变式：草稿开头只留在本机协作目录；这张单不碰 HANDOFF.md。"""

    def test_draft_opening_stays_in_the_coordination_directory(self):
        handoff = self.coord / "HANDOFF.md"
        handoff.write_text(HANDOFF_TEXT, encoding="utf-8")
        (self.coord / "decisions.md").write_text(DECISIONS_TEXT, encoding="utf-8")
        handoff_before = (handoff.read_bytes(), handoff.stat().st_mtime_ns)
        self.seat(SESSION_A)
        borrow, limit = self.two_owed()
        at = T0 + minutes(10)

        listed = self.listed(at)
        self.assertIn(BORROW_NAME, listed, "冷读通过的草稿要记下来")
        self.assertIn(LIMIT_NAME, listed, "冷读通过的草稿要记下来")
        # 记下之后把各处都跑一遍：叫醒、座位检查、全貌总览、手动销账、决定不发。
        self.wake(at)
        self.mine(at)
        self.ledger(at)
        self.owed("sent", borrow, now=at)
        self.owed("drop", limit, "--why", "交办人已在电话里问到结果，这份不用再发", now=at)

        with self.subTest("HANDOFF.md 没动（保持）"):
            self.assertEqual((handoff.read_bytes(), handoff.stat().st_mtime_ns), handoff_before)

        # 两份草稿各自的开头（规整后的前十来个字，不含标点）；另查一遍 JSON 转义后的写法。
        openings = ["借书页空白的问题已经修好", "每人一次最多借三本的设置已经生效"]
        needles = [form.encode("utf-8") for opening in openings
                   for form in (opening, json.dumps(opening)[1:-1])]
        with self.subTest("协作目录和草稿以外的文件里没有草稿开头"):
            leaked = []
            for parent, _dirs, names in os.walk(self.tmp):
                for name in names:
                    path = Path(parent) / name
                    if self.coord in path.parents or path in (borrow, limit):
                        continue
                    content = path.read_bytes()
                    if any(needle in content for needle in needles):
                        leaked.append(path.relative_to(self.tmp).as_posix())
            self.assertEqual(leaked, [], "草稿开头只许留在协作目录里")
        with self.subTest("没有带着草稿开头去调 gh 或 herdr"):
            for call in self.calls_made():
                sent = json.dumps(call, ensure_ascii=False)
                for opening in openings:
                    self.assertNotIn(opening, sent, f"{call['tool']} 的调用里出现了草稿开头")


class HerdrAgentSessionTest(OwedCase):
    """按 AI 名字从 herdr 取会话号（#156）。"""

    def test_looks_up_session_by_agent_name(self):
        state = json.loads(self.herdr_state.read_text(encoding="utf-8"))
        worker_pane = "w1:p2"
        worker_name = "sf-worker-1"
        state["agents"][worker_pane] = {
            "name": worker_name,
            "pane_id": worker_pane,
            "workspace_id": "w1",
            "cwd": str(self.repo),
            "agent": "claude",
            "agent_session": {"value": SESSION_B},
        }
        self.herdr_state.write_text(json.dumps(state, indent=2), encoding="utf-8")

        code = (
            "import json, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import owed\n"
            "print(json.dumps(owed.herdr_agent_session(sys.argv[2])))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code, str(SCRIPTS), worker_name],
            cwd=self.repo,
            env=self.env(pane=None),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=TIMEOUT,
        )
        self.assertEqual((result.returncode, result.stderr), (0, ""), self.shown(result))
        self.assertEqual(json.loads(result.stdout), SESSION_B, self.shown(result))


class BlankPaneTest(OwedCase):
    """窗格环境变量全是空白时按没设处理（#208）。"""

    def test_blank_pane_is_not_matched_against_any_agent(self):
        blank = "   "
        # 放一个名字正好是三个空格的 AI：只要拿空白去匹配，就会取到它的会话号。
        state = {"down": False, "agents": {"w1:p2": {
            "name": blank, "pane_id": "w1:p2", "workspace_id": "w1", "cwd": str(self.repo),
            "agent": "claude", "agent_session": {"value": SESSION_B}}}}
        self.herdr_state.write_text(json.dumps(state), encoding="utf-8")

        code = (
            "import json, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import owed\n"
            "print(json.dumps(owed.herdr_agent_session()))\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code, str(SCRIPTS)],
            cwd=self.repo,
            env=self.env(pane=blank),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=TIMEOUT,
        )
        self.assertEqual((result.returncode, result.stderr), (0, ""), self.shown(result))
        self.assertIsNone(json.loads(result.stdout), self.shown(result))


if __name__ == "__main__":
    unittest.main()
