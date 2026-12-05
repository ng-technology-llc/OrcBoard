"""新工单一露面就过隐私扫描（issue #11）：`ticket-gate.py --new` 和 `--wait-new`。

被测的是 skills/lead/scripts/ticket-gate.py 的命令行入口，一律当子进程跑，不读本机已投递的那份技能。

- GitHub 的返回现造：临时目录里放一个假的 `gh`，排在 PATH 最前，不联网。它只会 `issue list` 和 `issue view`，
  照 `--state`、`--label`、`--limit` 筛，只交回 `--json` 点了名的字段（真的 `gh` 也是这样：没点 `body`
  就拿不到正文），并把每次调用的参数记下来。
- 「真扫描」的用例跑检出里的 privacy_scan.py，名单是编出来的两个词，经环境变量 PRIVACY_TERMS 给；HOME 指到空的
  临时目录，不读本机的名单文件。
- 「打桩」的用例把整个 scripts 目录拷到临时目录，把里面的 privacy_scan.py 换成桩：桩记下每次调用的参数和标准输入，
  按 scan-plan.json 里写的「标准输入里有某段字就怎样退出」来答。要数扫描程序被调了几次、要它退出 2，都靠这个桩。
- 工单里的「隐私内容」都是程序拼出来的虚构值：一个邮箱、名单里的两个词、一个绝对路径。本文件里没有它们的整串。

每个类的说明里写了哪些用例今天就该是绿的（单子里标明是现有行为、要锁住的），其余的今天不通过，等实现。
"""
from __future__ import annotations

import ast
import importlib.util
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
GATE = SCRIPTS / "ticket-gate.py"
SCAN = SCRIPTS / "privacy_scan.py"
WAKE = SCRIPTS / "wake.py"
WAKE_DOC = SKILL / "WAKE.md"
DISPATCH_DOC = SKILL / "DISPATCH.md"

# 传给 --repo 的仓库名，编的；假的 gh 不看它是谁。
REPO = "harbor-works/tide-board"
# 只防卡死：结论不看跑得快慢。
TIMEOUT = 300
# `--wait-new` 该打印完就结束。它要是还在等，就让它等满这么久再判失败；轮询间隔压到接近 0。
WAIT_CEILING = 120
WAIT_INTERVAL = "0.01"

# 编出来的名单：一个项目名、一个账号名。
PROJECT_TERM, ACCOUNT_TERM = "embergate-almanac", "fennelbrook"
TERMS_JSON = json.dumps({"project": [{"term": PROJECT_TERM}], "account": [{"term": ACCOUNT_TERM}]})
# 虚构的邮箱，分段拼：整串写在文件里会被提交前的隐私闸拦下。域名不在扫描程序放行的那几种里。
EMAIL = "@".join(("depot-clerk7", ".".join(("mossgate-ferry", "org"))))
# 虚构的绝对路径，同样分段拼。桩在「没有结论」时把它写进标准错误，看被测程序会不会原样转出来。
LEAKY_PATH = "/" + "/".join(("home", ACCOUNT_TERM, ".config", "orcboard", "privacy-terms.json"))

SETTING_BAD_PRIVACY = "missing: dispatch.json privacy（须为 off 或 required）"
NO_VERDICT = "没有结论"

FAKE_GH = r'''"""假的 gh：只读，只会 `issue list` 和 `issue view`；每次调用把参数记进 gh-calls.jsonl。"""
import json
import sys
from pathlib import Path

KNOWN_FIELDS = ("number", "title", "body", "labels", "state", "createdAt", "updatedAt", "closedAt", "url",
                "author", "assignees", "comments")
here = Path(__file__).resolve().parent
argv = sys.argv[1:]
with open(here / "gh-calls.jsonl", "a", encoding="utf-8") as log:
    log.write(json.dumps(argv, ensure_ascii=False) + "\n")


def option(name):
    return argv[argv.index(name) + 1] if name in argv[:-1] else None


def refuse(text):
    sys.stderr.write(text + "\n")
    sys.exit(1)


issues = json.loads((here / "issues.json").read_text(encoding="utf-8"))
if argv[:2] == ["issue", "list"]:
    state = (option("--state") or "open").lower()
    if state != "all":
        issues = [issue for issue in issues if issue["state"].lower() == state]
    for index, word in enumerate(argv[:-1]):
        if word == "--label":
            issues = [issue for issue in issues if argv[index + 1] in [label["name"] for label in issue["labels"]]]
    issues = issues[: int(option("--limit") or 30)]
elif argv[:2] == ["issue", "view"] and len(argv) > 2:
    issues = [issue for issue in issues if str(issue["number"]) == argv[2]]
    if not issues:
        refuse("GraphQL: Could not resolve to an Issue with the number of " + argv[2] + ".")
else:
    refuse("fake gh: 这个替身只会 issue list 和 issue view")
if option("--json") is None:
    refuse("fake gh: 这个替身只会带 --json 的调用")
fields = option("--json").split(",")
for field in fields:
    if field not in KNOWN_FIELDS:
        refuse('Unknown JSON field: "' + field + '"')
picked = [{field: issue[field] for field in fields} for issue in issues]
json.dump(picked[0] if argv[1] == "view" else picked, sys.stdout, ensure_ascii=False)
sys.stdout.write("\n")
'''

STUB_SCAN = r'''"""扫描程序的桩：记下每次调用的参数和标准输入，按 scan-plan.json 里第一条对得上的规矩退出。"""
import json
import sys
from pathlib import Path

here = Path(__file__).resolve().parent
text = sys.stdin.buffer.read().decode("utf-8", "replace")
with open(here / "scan-calls.jsonl", "a", encoding="utf-8") as log:
    log.write(json.dumps({"argv": sys.argv[1:], "stdin": text}, ensure_ascii=False) + "\n")
for rule in json.loads((here / "scan-plan.json").read_text(encoding="utf-8")):
    if rule["when"] in text:
        sys.stdout.buffer.write(rule.get("stdout", "").encode("utf-8"))
        sys.stderr.buffer.write(rule.get("stderr", "").encode("utf-8"))
        sys.exit(rule["exit"])
sys.exit(0)
'''

# `ticket-gate.py --new` 的桩，给 wake.py 那一条用：打印两行 `new:` 和一行标准错误，退出 2。
STUB_GATE_FOR_WAKE = r'''import json
import sys
from pathlib import Path

here = Path(__file__).resolve().parent
(here / "gate-argv.json").write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
plan = json.loads((here / "gate-plan.json").read_text(encoding="utf-8"))
sys.stdout.buffer.write(plan["stdout"].encode("utf-8"))
sys.stderr.buffer.write(plan["stderr"].encode("utf-8"))
sys.exit(plan["exit"])
'''


def label(name: str) -> dict:
    return {"id": f"LA_{name}", "name": name, "description": "", "color": "ededed"}


def ticket(number: int, title: str, body: str, labels: tuple[str, ...] = ("ready-for-agent",),
           created: str = "2026-12-01T17:05:00Z", state: str = "OPEN") -> dict:
    """一张工单，字段照 `gh issue list --json …` 能给的样子。"""
    return {
        "number": number,
        "title": title,
        "body": body,
        "labels": [label(name) for name in labels],
        "state": state,
        "createdAt": created,
        "updatedAt": created,
        "closedAt": None,
        "url": f"https://github.com/{REPO}/issues/{number}",
        "author": {"login": "octo-keeper", "is_bot": False},
        "assignees": [],
        "comments": [],
    }


def body_text(owner: str, problem: str, writable: str = "docs/roles.md", risk: str = "低") -> str:
    """一张照规矩写的工单正文：主路径读得出依赖、可写的文件和负责。"""
    return "\n".join([
        "来源：R31",
        "",
        f"风险：{risk}",
        "",
        "## 负责",
        "",
        f"- {owner}",
        "",
        "## 要解决的问题",
        "",
        problem,
        "",
        "## 依赖",
        "",
        "- 无",
        "",
        "## 可写的文件",
        "",
        f"- `{writable}`",
        "",
    ])


def expected_line(issue: dict) -> str:
    """没有命中的工单今天打印的那一行：标题原样，标签照 gh 给的顺序。"""
    names = ",".join(item["name"] for item in issue["labels"])
    return f"new: #{issue['number']} {issue['title']} labels={names}"


def masked_line(issue: dict, verdict: str) -> str:
    """有命中或没有结论的工单该打印的那一行：标题换成 ***，行尾是类别名或「没有结论」。"""
    names = ",".join(item["name"] for item in issue["labels"])
    return f"new: #{issue['number']} *** labels={names} 隐私={verdict}"


def seen_record(issue: dict) -> dict:
    return {"labels": sorted(item["name"] for item in issue["labels"])}


def lines_of(text: str) -> list[str]:
    return [line for line in text.splitlines() if line.strip()]


def shown(res: subprocess.CompletedProcess) -> str:
    return f"\n退出码 {res.returncode}\n标准输出：\n{res.stdout}标准错误：\n{res.stderr}"


def path_without_shims() -> list[str]:
    """当前 PATH 去掉各份技能副本的外壳目录：测试不经过本机已安装的那份。"""
    return [directory for directory in os.environ.get("PATH", os.defpath).split(os.pathsep)
            if directory and not os.path.exists(os.path.join(directory, os.pardir, "gh_guard.py"))]


def bullet_block(text: str, start: str) -> str:
    """文档里以 `start` 开头的那一条，连同它后面缩进的续行。"""
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if line.startswith(start):
            end = index + 1
            while end < len(lines) and (not lines[end].strip() or lines[end][0] in " \t"):
                end += 1
            return "\n".join(lines[index:end])
    return ""


class GateCase(unittest.TestCase):
    """临时目录里的假 gh、协作目录和空 HOME；`new`、`wait_new`、`main_path` 各跑一次被测程序。"""

    maxDiff = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-gate-new-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bin = self.tmp / "bin"
        self.home = self.tmp / "home"
        self.work = self.tmp / "work"
        for directory in (self.bin, self.home, self.work):
            directory.mkdir()
        self.coord = self.new_coord("coord")
        self.gate_script = GATE
        self.scan_dir: Path | None = None
        (self.bin / "fake_gh.py").write_text(FAKE_GH, encoding="utf-8")
        self.write_executable(self.bin / "gh", "\n".join([
            "#!/bin/sh",
            f'exec {shlex.quote(sys.executable)} -I {shlex.quote(str(self.bin / "fake_gh.py"))} "$@"',
            "",
        ]))
        # 主路径会问 herdr 有哪些窗口在跑；这里一个都没有。同时放入 hc 不可用伴生替身避免落入 tools/fake-bin/hc。
        self.write_executable(self.bin / "herdr", "\n".join([
            "#!/bin/sh",
            """echo '{"result": {"tabs": [], "agents": []}}'""",
            "",
        ]))
        self.write_executable(self.bin / "hc", "\n".join([
            "#!/bin/sh",
            'echo \'{"error":{"kind":"server_not_running","message":"hc unavailable"}}\' >&2',
            "exit 127",
            "",
        ]))
        self.set_issues()

    # ---------- 夹具 ----------

    @staticmethod
    def write_executable(path: Path, text: str) -> None:
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)

    def new_coord(self, name: str) -> Path:
        coord = self.tmp / name
        coord.mkdir()
        return coord

    def set_issues(self, *issues: dict) -> None:
        (self.bin / "issues.json").write_text(json.dumps(list(issues), ensure_ascii=False), encoding="utf-8")

    def set_dispatch(self, data: object) -> None:
        text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
        (self.coord / "dispatch.json").write_text(text, encoding="utf-8")

    def require_privacy(self, since: str | None = None) -> None:
        self.set_dispatch({"repo": REPO, "privacy": "required", **({"privacy_since": since} if since else {})})

    def seen_path(self) -> Path:
        return self.coord / "gate-seen.json"

    def set_seen(self, data: dict) -> None:
        self.seen_path().write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    def seen(self) -> dict:
        """gate-seen.json 现在的内容；文件不在就是空的。"""
        if not self.seen_path().is_file():
            return {}
        return json.loads(self.seen_path().read_text(encoding="utf-8"))

    def use_stub_scanner(self, *plan: dict) -> None:
        """换成打桩的扫描程序：整个 scripts 目录拷一份，里面的 privacy_scan.py 是桩。"""
        self.scan_dir = self.tmp / "skill" / "scripts"
        shutil.copytree(SCRIPTS, self.scan_dir, ignore=shutil.ignore_patterns("__pycache__"))
        (self.scan_dir / "privacy_scan.py").write_text(STUB_SCAN, encoding="utf-8")
        self.gate_script = self.scan_dir / "ticket-gate.py"
        self.set_scan_plan(*plan)

    def set_scan_plan(self, *plan: dict) -> None:
        (self.scan_dir / "scan-plan.json").write_text(json.dumps(list(plan), ensure_ascii=False), encoding="utf-8")

    def scan_calls(self) -> list[dict]:
        log = self.scan_dir / "scan-calls.jsonl"
        if not log.is_file():
            return []
        return [json.loads(line) for line in lines_of(log.read_text(encoding="utf-8"))]

    def gh_calls(self) -> list[list[str]]:
        log = self.bin / "gh-calls.jsonl"
        if not log.is_file():
            return []
        return [json.loads(line) for line in lines_of(log.read_text(encoding="utf-8"))]

    # ---------- 跑被测程序 ----------

    def child_env(self, terms: str | None, *, path: str | None = None) -> dict[str, str]:
        """子进程的环境从头搭：不带调用者的 HERDR_*，也不带钩子里 git 设的 GIT_*；HOME 是空的临时目录，假的 gh 排在最前。"""
        env = {
            "PATH": os.pathsep.join([str(self.bin), *path_without_shims()]) if path is None else path,
            "HOME": str(self.home),
            "ORCBOARD_HOME": str(REPO_ROOT),
            "PYTHONIOENCODING": "utf-8",
            "PYTHONDONTWRITEBYTECODE": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
            # 扫描程序会问一句当前目录是不是 git 检出；不许它走出临时目录，找到别的检出里的放行清单。
            "GIT_CEILING_DIRECTORIES": os.pathsep.join((str(self.tmp), str(self.tmp.parent))),
        }
        if os.environ.get("ORCBOARD_FAKE_BIN_LOG"):
            env["ORCBOARD_FAKE_BIN_LOG"] = os.environ["ORCBOARD_FAKE_BIN_LOG"]
        if terms is not None:
            env["PRIVACY_TERMS"] = terms
        return env

    def gate(
        self, *args: str, terms: str | None = TERMS_JSON, limit: int = TIMEOUT, path: str | None = None
    ) -> subprocess.CompletedProcess:
        command = [sys.executable, str(self.gate_script), *args, "--repo", REPO, "--coord-dir", str(self.coord)]
        try:
            return subprocess.run(command, cwd=str(self.work), env=self.child_env(terms, path=path), capture_output=True,
                                  text=True, encoding="utf-8", errors="replace", timeout=limit)
        except subprocess.TimeoutExpired as late:
            out = late.stdout.decode("utf-8", "replace") if isinstance(late.stdout, bytes) else (late.stdout or "")
            self.fail(f"`ticket-gate.py {' '.join(args)}` 跑了 {limit} 秒还没结束（它不该接着等）。已打印：\n{out}")

    def new(self, terms: str | None = TERMS_JSON) -> subprocess.CompletedProcess:
        res = self.gate("--new", terms=terms)
        self.assert_only_lists_issues()
        return res

    def wait_new(self, terms: str | None = TERMS_JSON) -> subprocess.CompletedProcess:
        res = self.gate("--wait-new", "--interval", WAIT_INTERVAL, terms=terms, limit=WAIT_CEILING)
        self.assert_only_lists_issues()
        return res

    def main_path(self, terms: str | None = TERMS_JSON, *, path: str | None = None) -> subprocess.CompletedProcess:
        return self.gate("--prefix", "zz", terms=terms, path=path)

    def real_scan_classes(self, issue: dict) -> list[str]:
        """真的扫描程序对这张工单的标题和正文打印的类别名，按出现的先后，各一次。"""
        text = f"{issue['title']}\n\n{issue['body']}"
        res = subprocess.run([sys.executable, "-I", str(SCAN), "text"], cwd=str(self.work),
                             env=self.child_env(TERMS_JSON), input=text, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=TIMEOUT)
        self.assertEqual(res.returncode, 1, f"夹具里的 #{issue['number']} 该被真的扫描程序扫出命中" + shown(res))
        return list(dict.fromkeys(line.split()[0] for line in lines_of(res.stdout)))

    # ---------- 断言 ----------

    def assert_only_lists_issues(self) -> None:
        """不变式：只读 GitHub。`--new`、`--wait-new` 发出去的每一次 gh 调用都是 `issue list`。"""
        for call in self.gh_calls():
            self.assertEqual(call[:2], ["issue", "list"], f"`--new`、`--wait-new` 只许列工单，实际调了：gh {' '.join(call)}")

    def assert_says_nothing_of(self, res: subprocess.CompletedProcess, issue: dict, *values: str) -> None:
        """不变式：有命中或没有结论的工单，标准输出、标准错误和协作目录里的文件都不带它的标题和正文。"""
        phrases = [issue["title"], *values]
        phrases += [line.strip() for line in issue["body"].splitlines() if len(line.strip()) >= 8]
        places = {"标准输出": res.stdout, "标准错误": res.stderr}
        for path in sorted(self.coord.rglob("*")):
            if path.is_file() and path.name != "dispatch.json":
                places[f"协作目录里的 {path.name}"] = path.read_text(encoding="utf-8", errors="replace")
        for where, text in places.items():
            for phrase in phrases:
                self.assertNotIn(phrase, text, f"{where}带出了 #{issue['number']} 的文字")

    def assert_one_fixed_stderr_line(self, res: subprocess.CompletedProcess, count: int) -> str:
        """没有结论时标准错误只有一行：说隐私扫描没有结论、几张；不带绝对路径，不带临时目录。返回这一行。"""
        lines = lines_of(res.stderr)
        self.assertEqual(len(lines), 1, "没有结论时标准错误要正好一行固定文字" + shown(res))
        line = lines[0]
        self.assertIn("隐私", line, "标准错误那一行要说是隐私扫描没有结论" + shown(res))
        self.assertIn(str(count), re.findall(r"\d+", line), "标准错误那一行里要有没有结论的张数" + shown(res))
        self.assertNotRegex(line, r"""(?:^|[\s"'=:：，（(「])/[A-Za-z0-9_.-]""", "标准错误那一行带了绝对路径")
        for private in (str(self.tmp), str(self.home), LEAKY_PATH, str(REPO_ROOT)):
            self.assertNotIn(private, res.stderr, "标准错误带了本机的路径")
        return line


class RealScannerTests(GateCase):
    """`privacy` 为 `required`，跑检出里真的扫描程序。这一组今天都不通过。"""

    def setUp(self):
        super().setUp()
        self.require_privacy()

    def test_email_in_body_hides_the_title_and_is_reported_again(self):
        # 没打标签的工单，主路径从来不看：这正是要在露面时就扫的那一种。
        dirty = ticket(58, "导出角色表时把联系人一栏也带出来了", body_text(
            "角色表导出的列", f"导出的表格多了一栏联系人，里面是 {EMAIL}，周四之前要拿掉。"), labels=())
        known = ticket(12, "角色页的说明文字过长", body_text("角色页的说明文字", "说明有三屏，没人读完。"))
        self.set_issues(known, dirty)
        self.set_seen({"12": seen_record(known)})

        first = self.new()
        self.assertEqual(lines_of(first.stdout), [masked_line(dirty, "email")], shown(first))
        self.assertEqual(first.returncode, 0, shown(first))
        self.assert_says_nothing_of(first, dirty, EMAIL)
        self.assertEqual(self.seen(), {"12": seen_record(known)}, "有命中的工单不记进 gate-seen.json")

        again = self.new()
        self.assertEqual(lines_of(again.stdout), [masked_line(dirty, "email")], "有命中的工单下次还报" + shown(again))
        self.assertEqual(again.returncode, 0, shown(again))
        self.assert_says_nothing_of(again, dirty, EMAIL)
        self.assertEqual(self.seen(), {"12": seen_record(known)}, "再跑一次也不记")

    def test_ticket_cleaned_up_later_prints_its_title_and_is_recorded(self):
        title = "导出角色表时把联系人一栏也带出来了"
        dirty = ticket(58, title, body_text("角色表导出的列", f"多出来的那一栏里是 {EMAIL}。"), labels=("bug",))
        clean = ticket(58, title, body_text("角色表导出的列", "多出来的那一栏是联系人，要拿掉。"), labels=("bug",))
        other = ticket(59, "窗口列表按最近使用排序", body_text("窗口列表的排序", "现在按打开的先后排，常用的沉在下面。"))
        self.set_issues(dirty, other)

        first = self.new()
        self.assertEqual(lines_of(first.stdout), [masked_line(dirty, "email"), expected_line(other)], shown(first))
        self.assertEqual(self.seen(), {"59": seen_record(other)})

        self.set_issues(clean, other)
        second = self.new()
        self.assertEqual(lines_of(second.stdout), [expected_line(clean)], "正文改干净以后照常打印标题" + shown(second))
        self.assertEqual(second.returncode, 0, shown(second))
        self.assertEqual(self.seen(), {"58": seen_record(clean), "59": seen_record(other)}, "改干净以后记进 gate-seen.json")

        third = self.new()
        self.assertEqual(lines_of(third.stdout), [], "记下以后不再报" + shown(third))
        self.assertEqual(third.returncode, 0, shown(third))

    def test_hit_in_the_title_alone_counts_as_a_hit(self):
        by_term = ticket(61, f"{PROJECT_TERM} 的导出脚本超时", body_text(
            "导出脚本的超时", "跑到一半就停，日志里只有一行超时。"), labels=("bug",))
        by_email = ticket(62, f"转给 {EMAIL} 的报表没人收", body_text("报表的收件人", "报表每周一发一次，上周起没人回。"))
        self.set_issues(by_term, by_email)

        res = self.new()
        self.assertEqual(lines_of(res.stdout), [masked_line(by_term, "project"), masked_line(by_email, "email")],
                         shown(res))
        self.assertEqual(res.returncode, 0, shown(res))
        self.assert_says_nothing_of(res, by_term, PROJECT_TERM)
        self.assert_says_nothing_of(res, by_email, EMAIL)
        self.assertEqual(self.seen(), {}, "命中在标题里的工单同样不记")

    def test_clean_and_dirty_tickets_each_follow_their_own_rule(self):
        clean = ticket(70, "角色页打开慢", body_text("角色页的缓存", "每次打开都重新读一遍配置，窗口多的时候要等两三秒。"),
                       labels=("ready-for-agent", "enhancement"))
        dirty = ticket(71, f"把 {PROJECT_TERM} 的看板搬过来", body_text(
            "看板的搬迁", f"搬的时候记得通知 {EMAIL}，账号是 {ACCOUNT_TERM}。"), labels=("question",))
        self.set_issues(dirty, clean)
        classes = self.real_scan_classes(dirty)
        self.assertEqual(sorted(classes), ["account", "email", "project"], "夹具该有三类命中")

        res = self.new()
        # 类别名和先后以扫描程序打印的为准，逗号隔开；只有类别名，没有命中的内容。
        self.assertEqual(lines_of(res.stdout), [expected_line(clean), masked_line(dirty, ",".join(classes))], shown(res))
        self.assertEqual(res.returncode, 0, shown(res))
        self.assert_says_nothing_of(res, dirty, EMAIL, PROJECT_TERM, ACCOUNT_TERM)
        self.assertEqual(self.seen(), {"70": seen_record(clean)}, "干净的记下，有命中的不记")

    def test_label_change_is_scanned_before_it_is_reported(self):
        dirty = ticket(80, "同步脚本偶尔漏一条", body_text("同步脚本的重试", f"漏的那条每次都是发给 {EMAIL} 的。"),
                       labels=("bug", "ready-for-agent"))
        clean = ticket(81, "首页的角色数对不上", body_text("首页的角色数", "首页写 12 个，角色页数出来是 11 个。"),
                       labels=("bug", "ready-for-agent"))
        self.set_issues(dirty, clean)
        before = {"80": {"labels": ["bug"]}, "81": {"labels": ["bug"]}}
        self.set_seen(before)

        first = self.new()
        self.assertEqual(lines_of(first.stdout), [masked_line(dirty, "email"), expected_line(clean)], shown(first))
        self.assertEqual(first.returncode, 0, shown(first))
        self.assert_says_nothing_of(first, dirty, EMAIL)
        self.assertEqual(self.seen().get("81"), seen_record(clean), "标签变了、扫描干净的，记下新标签")
        self.assertNotEqual(self.seen().get("80"), seen_record(dirty), "标签变了、有命中的，不把新标签记成见过")

        again = self.new()
        self.assertEqual(lines_of(again.stdout), [masked_line(dirty, "email")], "有命中的那张下次还报" + shown(again))

    def test_wait_new_prints_a_hit_and_exits_0_without_waiting_on(self):
        dirty = ticket(50, "交接清单里留了联系方式", body_text("交接清单的内容", f"清单最后一行写着 {EMAIL}。"), labels=())
        clean = ticket(51, "交接清单缺一项", body_text("交接清单的条目", "少了「归还门禁卡」这一项。"))
        self.set_issues(dirty, clean)

        res = self.wait_new()
        self.assertEqual(lines_of(res.stdout), [masked_line(dirty, "email"), expected_line(clean)], shown(res))
        self.assertEqual(res.returncode, 0, shown(res))
        self.assert_says_nothing_of(res, dirty, EMAIL)
        self.assertEqual(self.seen(), {"51": seen_record(clean)})
        self.assertEqual(len(self.gh_calls()), 1, "打印完就结束，不再去列第二次")

    def test_machine_without_a_name_list_gives_no_verdict(self):
        # 这台机器上没有名单（没有 PRIVACY_TERMS，HOME 里也没有名单文件）：真的扫描程序退出 2，算没有结论。
        first = ticket(64, "夜间任务的日志太长", body_text("夜间任务的日志", "一晚上写了两万行，翻不到报错。"))
        second = ticket(65, "夜间任务偶尔跑两遍", body_text("夜间任务的排程", "周二那次十分钟里起了两回。"), labels=())
        self.set_issues(first, second)

        res = self.new(terms=None)
        self.assertEqual(lines_of(res.stdout), [masked_line(first, NO_VERDICT), masked_line(second, NO_VERDICT)],
                         shown(res))
        self.assertEqual(res.returncode, 2, shown(res))
        self.assert_one_fixed_stderr_line(res, 2)
        self.assert_says_nothing_of(res, first)
        self.assert_says_nothing_of(res, second)
        self.assertEqual(self.seen(), {}, "没有结论的工单不记进 gate-seen.json")


class StubScannerTests(GateCase):
    """`privacy` 为 `required`，扫描程序是桩：数它被调了几次、看它收到什么、让它退出 2。这一组今天都不通过。"""

    def setUp(self):
        super().setUp()
        self.require_privacy()
        self.use_stub_scanner({"when": EMAIL, "exit": 1, "stdout": "email stdin:11 1\n"})

    def no_verdict_rule(self, issue: dict, wording: str) -> dict:
        """桩对这张工单退出 2，标准错误里故意带上绝对路径和工单的标题：被测程序不许转出来。"""
        return {"when": issue["title"], "exit": 2,
                "stderr": f"privacy_scan: {wording} {LEAKY_PATH}（正在扫：{issue['title']}）\n"}

    def test_clean_ticket_is_scanned_and_printed_as_before(self):
        clean = ticket(90, "角色页打开慢", body_text("角色页的缓存", "每次打开都重新读一遍配置，窗口多的时候要等两三秒。"),
                       labels=("ready-for-agent", "enhancement"))
        closed = ticket(89, "角色页标题错字", body_text("角色页的标题", "「角色」写成了「角包」。"), state="CLOSED")
        self.set_issues(closed, clean)

        res = self.new()
        self.assertEqual(lines_of(res.stdout), ["new: #90 角色页打开慢 labels=ready-for-agent,enhancement"],
                         "干净的工单打印的行和现在一字不差" + shown(res))
        self.assertEqual(res.returncode, 0, shown(res))
        self.assertEqual(res.stderr, "", shown(res))
        self.assertEqual(self.seen(), {"90": {"labels": ["enhancement", "ready-for-agent"]}})
        calls = self.scan_calls()
        self.assertEqual(len(calls), 1, "报告之前要先扫这一张；扫描程序被调的次数不对")
        self.assertIn("text", calls[0]["argv"])
        self.assertNotIn("--rules-only", calls[0]["argv"], "不许给扫描加 --rules-only")
        self.assertIn(clean["title"], calls[0]["stdin"], "标题没有送去扫")
        self.assertIn(clean["body"], calls[0]["stdin"], "正文没有送去扫")

    def test_tickets_already_seen_are_neither_scanned_nor_reported(self):
        same = ticket(10, "交接清单里留了联系方式", body_text("交接清单的内容", f"清单最后一行写着 {EMAIL}。"))
        old_record = ticket(11, "交接清单缺一项", body_text("交接清单的条目", f"缺的那项问 {EMAIL}。"), labels=("bug",))
        unseen = ticket(13, "交接清单没有日期", body_text("交接清单的抬头", "抬头只有名字，不知道是哪天交接的。"), labels=())
        self.set_issues(same, old_record, unseen)
        # #11 是老记录：值是一个时间字符串，照现在的规矩当成见过、不报，只把标签补记上。
        self.set_seen({"10": seen_record(same), "11": "2026-11-30T10:00:00Z"})

        res = self.new()
        self.assertEqual(lines_of(res.stdout), [expected_line(unseen)], shown(res))
        self.assertEqual(res.returncode, 0, shown(res))
        self.assertEqual(self.seen(), {"10": seen_record(same), "11": seen_record(old_record), "13": seen_record(unseen)})
        calls = self.scan_calls()
        self.assertEqual(len(calls), 1, "只扫要报告的那一张")
        self.assertIn(unseen["title"], calls[0]["stdin"])

    def test_one_list_request_serves_every_ticket(self):
        issues = [
            ticket(33, "同步脚本偶尔漏一条", body_text("同步脚本的重试", f"漏的那条每次都是发给 {EMAIL} 的。")),
            ticket(34, "同步脚本的日志没有时间", body_text("同步脚本的日志", "每行只有内容，对不上是几点的事。"), labels=()),
            ticket(35, "同步脚本重复发通知", body_text("同步脚本的通知", "同一条通知一分钟里发了三遍。"), labels=("bug",)),
        ]
        self.set_issues(*issues)

        res = self.new()
        self.assertEqual(lines_of(res.stdout), [masked_line(issues[0], "email"), expected_line(issues[1]),
                                                expected_line(issues[2])], shown(res))
        calls = self.gh_calls()
        self.assertEqual(len(calls), 1, f"正文和创建时间要在列工单的那一次请求里一起取，不为每张工单多发请求；实际 {calls}")
        call = calls[0]
        self.assertEqual(call[:2], ["issue", "list"])
        self.assertEqual(call[call.index("--state") + 1], "open")
        self.assertEqual(call[call.index("--repo") + 1], REPO)
        fields = set(call[call.index("--json") + 1].split(","))
        self.assertLessEqual({"number", "title", "labels", "body", "createdAt"}, fields, "`--json` 要带上 body 和 createdAt")
        self.assertEqual(len(self.scan_calls()), 3, "三张要报告的工单各扫一次")

    def test_tickets_created_before_privacy_since_are_not_scanned(self):
        since = "2026-11-20T08:00:00Z"
        self.require_privacy(since)
        before = ticket(30, "旧的交接记录要不要留", body_text("旧交接记录的去留", f"当时的联系人是 {EMAIL}。"),
                        created="2026-11-19T23:10:00Z")
        at = ticket(31, "新的交接记录写在哪", body_text("新交接记录的位置", f"先问一下 {EMAIL}。"), created=since)
        after = ticket(32, "交接记录的模板", body_text("交接记录的模板", f"模板的样子找 {EMAIL} 要。"),
                       labels=("enhancement",), created="2026-11-27T04:30:00Z")
        self.set_issues(before, at, after)

        res = self.new()
        # privacy_since 之前建的不扫、照常打印；从那一刻起建的照扫（和主路径一致）。
        self.assertEqual(lines_of(res.stdout),
                         [expected_line(before), masked_line(at, "email"), masked_line(after, "email")], shown(res))
        self.assertEqual(res.returncode, 0, shown(res))
        self.assertEqual(self.seen(), {"30": seen_record(before)})
        calls = self.scan_calls()
        self.assertEqual(len(calls), 2, "只扫 privacy_since 那一刻起建的两张")
        for call in calls:
            self.assertNotIn(before["title"], call["stdin"], "privacy_since 之前建的工单被送去扫了")

    def test_scan_without_verdict_marks_that_ticket_and_still_handles_the_rest(self):
        # 没有结论的那张号小、排在前面：它后面的工单照常处理。
        stuck = ticket(44, "夜间任务的日志太长", body_text("夜间任务的日志", "一晚上写了两万行，翻不到报错。"), labels=("bug",))
        clean = ticket(45, "夜间任务偶尔跑两遍", body_text("夜间任务的排程", "周二那次十分钟里起了两回。"))
        self.set_issues(stuck, clean)
        self.set_scan_plan(self.no_verdict_rule(stuck, "名单文件读不了"))

        first = self.new()
        self.assertEqual(lines_of(first.stdout), [masked_line(stuck, NO_VERDICT), expected_line(clean)], shown(first))
        self.assertEqual(first.returncode, 2, "有工单没扫出结论时，全部打印完以后以 2 结束" + shown(first))
        line = self.assert_one_fixed_stderr_line(first, 1)
        self.assert_says_nothing_of(first, stuck)
        self.assertNotIn(clean["title"], first.stderr, "标准错误里不带工单的文字")
        self.assertEqual(self.seen(), {"45": seen_record(clean)}, "没有结论的不记，同一次里干净的照常记下")

        # 换一种没有结论的原因：标准错误那一行是固定文字，不拼异常原文，所以一个字都不变。
        self.set_scan_plan(self.no_verdict_rule(stuck, "内部错误 KeyError（第 733 行）"))
        second = self.new()
        self.assertEqual(lines_of(second.stdout), [masked_line(stuck, NO_VERDICT)], "没有结论的工单下次还报" + shown(second))
        self.assertEqual(second.returncode, 2, shown(second))
        self.assertEqual(self.assert_one_fixed_stderr_line(second, 1), line, "标准错误那一行不是固定文字")

        # 扫描程序恢复以后：照常打印标题，记下。
        self.set_scan_plan()
        third = self.new()
        self.assertEqual(lines_of(third.stdout), [expected_line(stuck)], shown(third))
        self.assertEqual(third.returncode, 0, shown(third))
        self.assertEqual(self.seen(), {"44": seen_record(stuck), "45": seen_record(clean)})

    def test_scanner_that_cannot_start_is_no_verdict(self):
        # 扫描程序起不来（文件不在）：Python 自己的报错里带着脚本的绝对路径，同样不许转出来。
        first = ticket(46, "夜间任务的日志太长", body_text("夜间任务的日志", "一晚上写了两万行，翻不到报错。"))
        second = ticket(47, "夜间任务偶尔跑两遍", body_text("夜间任务的排程", "周二那次十分钟里起了两回。"), labels=())
        self.set_issues(first, second)
        (self.scan_dir / "privacy_scan.py").unlink()

        res = self.new()
        self.assertEqual(lines_of(res.stdout), [masked_line(first, NO_VERDICT), masked_line(second, NO_VERDICT)],
                         shown(res))
        self.assertEqual(res.returncode, 2, shown(res))
        self.assert_one_fixed_stderr_line(res, 2)
        self.assertNotIn(str(self.scan_dir), res.stdout + res.stderr, "输出里带了扫描程序的绝对路径")
        self.assertEqual(self.seen(), {})

    def test_wait_new_prints_no_verdict_and_exits_2_without_waiting_on(self):
        stuck = ticket(52, "交接清单里留了联系方式", body_text("交接清单的内容", "清单最后一行是私人联系方式。"), labels=())
        clean = ticket(53, "交接清单缺一项", body_text("交接清单的条目", "少了「归还门禁卡」这一项。"))
        self.set_issues(stuck, clean)
        self.set_scan_plan(self.no_verdict_rule(stuck, "名单文件读不了"))

        res = self.wait_new()
        self.assertEqual(lines_of(res.stdout), [masked_line(stuck, NO_VERDICT), expected_line(clean)], shown(res))
        self.assertEqual(res.returncode, 2, "`--wait-new` 遇到没有结论，打印后以 2 结束" + shown(res))
        self.assert_one_fixed_stderr_line(res, 1)
        self.assert_says_nothing_of(res, stuck)
        self.assertEqual(self.seen(), {"53": seen_record(clean)})
        self.assertEqual(len(self.gh_calls()), 1, "打印完就结束，不再去列第二次")


class SettingTests(GateCase):
    """`dispatch.json` 怎么写，决定扫不扫。"""

    def tickets(self) -> tuple[dict, dict]:
        dirty = ticket(20, f"把 {PROJECT_TERM} 的看板搬过来", body_text("看板的搬迁", f"搬的时候记得通知 {EMAIL}。"),
                       labels=("ready-for-agent", "question"))
        clean = ticket(21, "看板的图例看不清", body_text("看板的图例", "灰底上的浅灰字，投到墙上就没了。"), labels=())
        return dirty, clean

    def test_privacy_off_or_no_dispatch_file_never_starts_the_scanner(self):
        # 今天就是绿的：`privacy` 不是 `required` 时，`--new`、`--wait-new` 和现在完全一样，扫描程序一次都不调。
        dirty, clean = self.tickets()
        self.set_issues(dirty, clean)
        self.use_stub_scanner({"when": EMAIL, "exit": 1, "stdout": "email stdin:11 1\n"})
        settings = {
            "没有 dispatch.json": None,
            "privacy 为 off": {"repo": REPO, "privacy": "off"},
            "没写 privacy": {"repo": REPO, "required_checks": ["test", "lead-slow"]},
            "privacy 为 off，另写了 privacy_since": {"repo": REPO, "privacy": "off",
                                             "privacy_since": "2026-11-20T08:00:00Z"},
        }
        for mode in ("--new", "--wait-new"):
            for index, (name, setting) in enumerate(settings.items()):
                with self.subTest(mode=mode, setting=name):
                    self.coord = self.new_coord(f"coord{mode}-{index}")
                    if setting is not None:
                        self.set_dispatch(setting)
                    res = self.new() if mode == "--new" else self.wait_new()
                    # 带着邮箱和名单里的词的那一张，也照现在的样子原样打印。
                    self.assertEqual(lines_of(res.stdout), [expected_line(dirty), expected_line(clean)], shown(res))
                    self.assertEqual(res.returncode, 0, shown(res))
                    self.assertEqual(res.stderr, "", shown(res))
                    self.assertEqual(self.seen(), {"20": seen_record(dirty), "21": seen_record(clean)})
                    self.assertEqual(self.scan_calls(), [], "privacy 不是 required 时不许调扫描程序")

    def test_unreadable_setting_prints_the_setting_line_and_records_nothing(self):
        # 今天不通过：设置读不了时，和主路径一样打印那一行设置问题、退出 2，什么都不记。
        dirty, clean = self.tickets()
        self.set_issues(dirty, clean)
        settings = {
            "privacy 写了别的值": json.dumps({"repo": REPO, "privacy": "on"}),
            "privacy_since 不是时间": json.dumps({"repo": REPO, "privacy": "required", "privacy_since": "上周五"}),
            "不是合法的 JSON": "{privacy: required",
            "顶层不是对象": json.dumps(["required"]),
        }
        seen_before = {"7": {"labels": ["bug"]}}
        for mode in ("--new", "--wait-new"):
            for had_seen in (True, False):
                for index, (name, setting) in enumerate(settings.items()):
                    with self.subTest(mode=mode, setting=name, had_seen=had_seen):
                        self.coord = self.new_coord(f"coord{mode}-{int(had_seen)}-{index}")
                        self.set_dispatch(setting)
                        if had_seen:
                            self.set_seen(seen_before)
                        raw_before = self.seen_path().read_bytes() if had_seen else None
                        # 主路径今天怎么说，`--new`、`--wait-new` 就怎么说。
                        main = self.main_path()
                        self.assertEqual(main.returncode, 2, "夹具不对：主路径该因为设置问题退出 2" + shown(main))
                        setting_lines = lines_of(main.stdout)
                        self.assertEqual(len(setting_lines), 1, "夹具不对：主路径该只打印一行设置问题" + shown(main))
                        self.assertTrue(setting_lines[0].startswith("missing: dispatch.json"), shown(main))
                        if name == "privacy 写了别的值":
                            self.assertEqual(setting_lines, [SETTING_BAD_PRIVACY])

                        res = self.new() if mode == "--new" else self.wait_new()
                        self.assertEqual(lines_of(res.stdout), setting_lines, "要和主路径一样只打印那一行设置问题" + shown(res))
                        self.assertEqual(res.returncode, 2, shown(res))
                        self.assert_says_nothing_of(res, dirty, EMAIL, PROJECT_TERM)
                        if had_seen:
                            self.assertEqual(self.seen_path().read_bytes(), raw_before, "gate-seen.json 被改了")
                        else:
                            self.assertFalse(self.seen_path().exists(), "设置读不了时不该写出 gate-seen.json")


class MainPathTests(GateCase):
    """不变式：主路径（不带 `--new`、`--wait-new`）的行为不变。这一组今天就是绿的。"""

    def tickets(self) -> tuple[dict, dict]:
        clean = ticket(41, "角色页的说明文字过长", body_text("角色页的说明文字", "说明有三屏，没人读完。", "docs/roles.md"))
        dirty = ticket(42, "看板搬迁的说明", body_text(
            "看板搬迁的说明", f"搬 {PROJECT_TERM} 的看板之前先通知 {EMAIL}。", "docs/moving.md"))
        return clean, dirty

    def test_main_path_still_reports_each_privacy_class_as_missing(self):
        clean, dirty = self.tickets()
        self.set_issues(clean, dirty)
        self.require_privacy()

        res = self.main_path()
        # 名单里的词也要照样报：给扫描加 --rules-only 的话，「隐私 project」这一行就没了。
        self.assertEqual(lines_of(res.stdout),
                         ["startable: #41", "missing: #42 隐私 email", "missing: #42 隐私 project"], shown(res))
        self.assertEqual(res.returncode, 0, shown(res))
        for value in (EMAIL, PROJECT_TERM, dirty["title"]):
            self.assertNotIn(value, res.stdout + res.stderr)

    def test_main_path_still_stops_when_the_scan_gives_no_verdict(self):
        clean, dirty = self.tickets()
        self.set_issues(clean, dirty)
        self.require_privacy()

        res = self.main_path(terms=None)
        # 主路径没有结论时整个停下，一行 startable 都不打印；`--new` 那边的「其余照常」不许带到这里来。
        self.assertEqual(lines_of(res.stdout), [], shown(res))
        self.assertEqual(res.returncode, 2, shown(res))
        self.assertTrue(res.stderr.startswith("error: 隐私扫描没有结果，不放行："), shown(res))

    def test_main_path_does_not_scan_when_privacy_is_off(self):
        clean, dirty = self.tickets()
        self.set_issues(clean, dirty)
        self.use_stub_scanner({"when": EMAIL, "exit": 1, "stdout": "email stdin:11 1\n"})

        res = self.main_path()
        self.assertEqual(lines_of(res.stdout), ["startable: #41", "startable: #42"], shown(res))
        self.assertEqual(res.returncode, 0, shown(res))
        self.assertEqual(self.scan_calls(), [])

    def test_main_path_stops_with_exit_2_when_gh_cannot_start(self):
        clean, dirty = self.tickets()
        self.set_issues(clean, dirty)
        herdr_only = self.tmp / "herdr-only"
        herdr_only.mkdir()
        self.write_executable(herdr_only / "herdr", "\n".join([
            "#!/bin/sh",
            """echo '{"result": {"snapshot": {"tabs": [], "agents": []}}}'""",
            "",
        ]))

        res = self.main_path(path=str(herdr_only))
        self.assertEqual(res.returncode, 2, shown(res))
        self.assertEqual(res.stdout, "", shown(res))
        self.assertNotIn("startable:", res.stdout, shown(res))
        err_lines = lines_of(res.stderr)
        self.assertEqual(len(err_lines), 1, shown(res))
        self.assertTrue(err_lines[0].startswith("error: gh issue list: "), shown(res))
        self.assertIn("No such file or directory", err_lines[0], shown(res))
        self.assertFalse((self.coord / "gate-last.json").exists(), shown(res))

    def test_main_path_ignores_unreadable_herdr_and_still_reports_startable(self):
        clean, dirty = self.tickets()
        self.set_issues(clean, dirty)
        self.write_executable(self.bin / "herdr", "\n".join([
            "#!/bin/sh",
            """echo '{"result": {"snapshot": {"tabs": [{"label": "zz-x41"}], "agents": []}}}'""",
            "",
        ]))

        running = self.main_path()
        self.assertEqual(running.returncode, 0, shown(running))
        self.assertEqual(lines_of(running.stdout), ["startable: #42"], shown(running))
        self.assertEqual(running.stderr, "", shown(running))

        self.write_executable(self.bin / "herdr", "\n".join([
            "#!/bin/sh",
            """echo '{"error": {"code": "server_not_running", "message": "down"}}' >&2""",
            "exit 1",
            "",
        ]))

        down = self.main_path()
        self.assertEqual(down.returncode, 0, shown(down))
        self.assertEqual(lines_of(down.stdout), ["startable: #41", "startable: #42"], shown(down))
        self.assertEqual(down.stderr, "", shown(down))


class WakeTests(unittest.TestCase):
    """`wake.py` 的 `new_ticket_lines` 不用改：`new:` 行整行转交，退出码不是 0 时另交一条错误。今天就是绿的。"""

    def test_wake_hands_back_both_new_lines_and_one_error_when_the_gate_exits_2(self):
        tmp = Path(tempfile.mkdtemp(prefix="lead-gate-new-wake-")).resolve()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        scripts, coord = tmp / "scripts", tmp / "coord"
        scripts.mkdir()
        coord.mkdir()
        new_lines = ["new: #44 *** labels=bug 隐私=没有结论", "new: #45 夜间任务偶尔跑两遍 labels=ready-for-agent"]
        stderr_line = "error: 隐私扫描没有结论：1 张"
        (scripts / "ticket-gate.py").write_text(STUB_GATE_FOR_WAKE, encoding="utf-8")
        (scripts / "gate-plan.json").write_text(json.dumps(
            {"stdout": "".join(f"{line}\n" for line in new_lines), "stderr": stderr_line + "\n", "exit": 2},
            ensure_ascii=False), encoding="utf-8")

        path_before = list(sys.path)
        try:
            spec = importlib.util.spec_from_file_location("lead_wake_under_ticket_gate_new", WAKE)
            wake = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(wake)
        finally:
            sys.path[:] = path_before
        with mock.patch.object(wake, "SCRIPT_DIR", scripts):
            lines, errors = wake.new_ticket_lines(coord)

        self.assertEqual(json.loads((scripts / "gate-argv.json").read_text(encoding="utf-8")),
                         ["--new", "--coord-dir", str(coord)], "wake.py 该照原样起 `ticket-gate.py --new`")
        self.assertEqual(lines, new_lines, "两行 `new:` 都要交回去，行尾的「隐私=」原样带着")
        self.assertEqual(errors, [f"error: ticket-gate --new {stderr_line}"], "退出 2 时另交一条错误")


class DocumentTests(unittest.TestCase):
    """要做的事第 6、7 条：领队照着做的两份说明各补一句。今天不通过。"""

    def test_wake_document_says_what_a_privacy_mark_on_a_new_line_means(self):
        block = bullet_block(WAKE_DOC.read_text(encoding="utf-8"), "- `new:`")
        self.assertTrue(block, "WAKE.md 里找不到讲 `new:` 的那一条")
        self.assertIn("隐私=", block, "WAKE.md 讲 `new:` 的那一条要说明行里带「隐私=」是什么意思")
        self.assertIn("--wait-new", block, "WAKE.md 讲 `new:` 的那一条要说明这样的行没清掉之前不重新起 `--wait-new`")

    def test_dispatch_document_says_the_privacy_switch_also_covers_new_and_wait_new(self):
        block = bullet_block(DISPATCH_DOC.read_text(encoding="utf-8"), "- `privacy`:")
        self.assertTrue(block, "DISPATCH.md 里找不到讲 `privacy` 开关的那一段")
        for flag in ("`--new`", "`--wait-new`"):
            self.assertIn(flag, block, f"DISPATCH.md 讲 `privacy` 开关的那一段要说明它也管 {flag}")


class InvariantTests(unittest.TestCase):
    """不变式：只用标准库。今天就是绿的。"""

    def test_gate_imports_only_the_standard_library(self):
        imported = set()
        for node in ast.walk(ast.parse(GATE.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add("." * node.level + (node.module or "").split(".")[0])
        self.assertTrue(imported, "没读出任何导入，这一条就没查到东西")
        self.assertEqual(
            sorted(imported - set(sys.stdlib_module_names) - {"_product", "orc"}),
            [],
            "ticket-gate.py 只许用标准库和产品底座",
        )


if __name__ == "__main__":
    unittest.main()
