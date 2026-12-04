"""写测试的规矩只有一份正文（#44）：在 `skills/lead/TEST-RULES.md`，别处只引用；规矩不超过 12 条。

查的是检出里的文件本身，不打桩：规矩文件、四份任务书、`docs/testing.md`，以及仓库里每一份受版本控制的
`.md`（用本机真的 git 列出，不经过已安装的那份领队工具）。`RulesFileTest.root` 指向哪个目录，就查那个目录下
的同名文件；`MutationTest` 把这些文件拷进临时目录、改坏一处，再把 `RulesFileTest` 整个跑一遍，看对应的用例
是不是变红。

规矩的条文不抄进这个文件：要用到某一条的第一句时，从被查的那份规矩文件里现取。
"""

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

RULES_FILE = "skills/lead/TEST-RULES.md"
RULES_NAME = "TEST-RULES.md"
RULES_TITLE = "规矩"
CHANGE_TITLE = "怎么改这份规矩"
MAX_RULES = 12

TEST_WRITER = "skills/lead/briefs/test-writer.md"
IMPLEMENT = "skills/lead/briefs/implement.md"
FIXER = "skills/lead/briefs/fixer.md"
REVIEW = "skills/lead/briefs/review.md"
PROJECT_DOC = "docs/testing.md"
BRIEF_DIR = "skills/lead/briefs/"
WORK_TITLE = "Work"

# 「只引用」点名的五处：（路径, 说法）。每处各自要提到规矩文件的名字。
MUST_REFER = (
    (TEST_WRITER, "测试写手的任务书"),
    (IMPLEMENT, "实现者的任务书"),
    (FIXER, "修复工人的任务书"),
    (REVIEW, "评审的任务书"),
    (PROJECT_DOC, "项目的测试文档"),
)

# `docs/testing.md` 新加的一节：编号和标题由工单定，加在末尾，前面八节的编号不动。
DOC_SECTION = "9. 写测试"
DOC_PREVIOUS_PREFIX = "8."

# 测试写手任务书里原来各写一遍的规矩本身（第 4、7 条）：改成指过去以后，这几句不该还在。
RESTATED_RULES = (
    "does not satisfy the red-test requirement",
    "Test conclusions must not depend on machine speed",
    "测试的结论不能取决于机器快慢",
)
# 留下的做法：新测试连跑两遍、按次数驱动桩。写法可以换，意思要在。
KEPT_PRACTICE = (
    ("新测试连跑两遍", re.compile(r"twice|two\b[^.。]*\bruns|两遍", re.IGNORECASE)),
    ("按次数驱动桩", re.compile(r"call count|按次数", re.IGNORECASE)),
)
COMMIT_WITHOUT_HOOKS = "commit --no-verify"
EXTERNAL_LINK = re.compile(r"https?://|www\.", re.IGNORECASE)

# 钩子里 git 会设的变量；测试在钩子里跑时不能带着它们去问 git（tools/check-fast.sh 第 11 行同一组）。
GIT_HOOK_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")
# 上限放宽：结论不取决于机器快慢。
TIMEOUT = 300

FENCE_OPEN = re.compile(r" {0,3}(`{3,}|~{3,})")
NUMBERED_ITEM = re.compile(r"(\d+)[.)][ \t]+(\S.*)$")
# 比对前去掉的东西：空白，和 Markdown 的强调、代码、标题、引用记号。
MARKS = re.compile(r"[\s`*_~#>]")

COUNT_CASE = "test_rule_count_is_between_one_and_twelve"
WHY_CASE = "test_each_rule_says_why_after_its_first_sentence"
NO_COPY_CASE = "test_no_rule_first_sentence_is_copied_into_another_tracked_markdown_file"
REFER_CASE = "test_each_brief_and_the_project_doc_refers_to_rules_file"
SECTIONS_CASE = "test_rules_file_has_rules_section_then_how_to_change_section"
ONLY_TEST_WRITER_CASE = "test_only_the_test_writer_brief_gives_the_commit_without_hooks"


def real_git():
    """本机真的 git：PATH 里各份技能副本的外壳目录不算。"""
    kept = [directory for directory in os.environ.get("PATH", "").split(os.pathsep)
            if directory and not os.path.exists(os.path.join(directory, os.pardir, "gh_guard.py"))]
    return shutil.which("git", path=os.pathsep.join(kept))


def tracked_markdown(root=ROOT):
    """root 这个检出里受版本控制的 `.md`（相对路径，斜杠分隔）。列不出来时返回 None。"""
    git = real_git()
    if git is None:
        return None
    env = {name: value for name, value in os.environ.items() if name not in GIT_HOOK_VARS}
    done = subprocess.run([git, "ls-files", "-z", "--", "*.md"], cwd=root, env=env,
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=TIMEOUT)
    if done.returncode != 0:
        return None
    return tuple(sorted(name for name in os.fsdecode(done.stdout).split("\0") if name))


def plain_lines(text):
    """围栏代码块以外的各行（行里不含换行）。写在代码块里的标题不是标题，编号也不是条目。"""
    kept, fence = [], None
    for line in text.splitlines():
        if fence is None:
            opened = FENCE_OPEN.match(line)
            if opened:
                fence = opened.group(1)
            else:
                kept.append(line)
        elif line.strip().startswith(fence) and not line.strip().strip(fence[0]):
            fence = None
    return kept


def second_level_titles(text):
    """二级标题的文字，按出现的先后。"""
    return [line[3:].strip() for line in plain_lines(text) if line.startswith("## ")]


def section_body(text, title):
    """标题是 title 的二级小节的正文各行（不含标题那一行），到下一个一级或二级标题之前。没有这一节返回 None。"""
    body, inside = [], False
    for line in plain_lines(text):
        if re.match(r"#{1,2} ", line):
            if inside:
                break
            inside = line.startswith("## ") and line[3:].strip() == title
            continue
        if inside:
            body.append(line)
    return body if inside or body else None


def numbered_items(lines):
    """这些行里顶格的编号条目：[(编号, 条目全文)]。条目从「数字. 」那一行起，到下一个编号条目之前。"""
    items = []
    for line in lines:
        found = NUMBERED_ITEM.match(line)
        if found:
            items.append((int(found.group(1)), [found.group(2)]))
        elif items:
            items[-1][1].append(line)
    return [(number, "\n".join(body).strip()) for number, body in items]


def rule_items(text):
    """规矩文件 `## 规矩` 一节里的编号条目；没有这一节返回 None。"""
    body = section_body(text, RULES_TITLE)
    return None if body is None else numbered_items(body)


def first_sentence(item):
    """一条规矩的第一句：到第一个「。」为止，不含「。」。"""
    return item.split("。", 1)[0]


def squeeze(text):
    """去掉空白和 Markdown 记号，只留下字。"""
    return MARKS.sub("", text)


def paragraphs(lines):
    """按空行分段。"""
    return [part for part in re.split(r"\n[ \t]*\n", "\n".join(lines)) if part.strip()]


def one_line(text):
    """连续的空白并成一个空格：断行的地方不影响找一句话。"""
    return re.sub(r"\s+", " ", text)


def standalone(digit):
    """单独出现的这个数字：不是别的数的一部分（前后不挨着数字，也不是小数里的一位）。句末的句点不算。"""
    return re.compile(rf"(?<![\d.]){digit}(?!\d|\.\d)")


class RulesFileTest(unittest.TestCase):
    root = ROOT       # 被查的文件所在的检出
    markdown = None   # 这个检出里受版本控制的 .md；None 表示现在问 git
    maxDiff = None

    def read(self, name):
        path = self.root / name
        self.assertTrue(path.is_file(), f"{name} 不在")
        return path.read_text(encoding="utf-8")

    def rules(self):
        """规矩文件里的编号条目，至少要有 `## 规矩` 这一节。"""
        items = rule_items(self.read(RULES_FILE))
        self.assertIsNotNone(items, f"{RULES_FILE} 里没有标题是「{RULES_TITLE}」的二级小节")
        return items

    def other_markdown(self):
        """规矩文件以外、受版本控制的 .md。"""
        names = self.markdown if self.markdown is not None else tracked_markdown(self.root)
        self.assertIsNotNone(names, "列不出受版本控制的 .md：这里不是 git 检出，或者找不到 git")
        others = [name for name in names if name != RULES_FILE and (self.root / name).is_file()]
        self.assertGreaterEqual(len(others), len(MUST_REFER), f"受版本控制的 .md 只列出 {len(others)} 份，不像是整个仓库")
        return others

    def work_section(self):
        body = section_body(self.read(TEST_WRITER), WORK_TITLE)
        self.assertIsNotNone(body, f"{TEST_WRITER} 里没有「## {WORK_TITLE}」一节")
        return body

    def doc_section(self):
        body = section_body(self.read(PROJECT_DOC), DOC_SECTION)
        self.assertIsNotNone(body, f"{PROJECT_DOC} 里没有「## {DOC_SECTION}」一节")
        return "\n".join(body)

    # ── 规矩文件本身 ──────────────────────────────────────────────

    def test_rules_file_has_rules_section_then_how_to_change_section(self):
        """要做的事 1：规矩文件分两节，先「规矩」后「怎么改这份规矩」；后一节不编号，不算条数。"""
        text = self.read(RULES_FILE)
        titles = second_level_titles(text)
        for title in (RULES_TITLE, CHANGE_TITLE):
            with self.subTest(title=title):
                self.assertEqual(titles.count(title), 1,
                                 f"{RULES_FILE} 里标题是「{title}」的二级小节应当恰好一节；现在的二级标题：{titles}")
        self.assertEqual([title for title in titles if title in (RULES_TITLE, CHANGE_TITLE)],
                         [RULES_TITLE, CHANGE_TITLE], f"「{RULES_TITLE}」一节应当排在「{CHANGE_TITLE}」前面")
        numbered = numbered_items(section_body(text, CHANGE_TITLE) or [])
        self.assertEqual([number for number, _ in numbered], [],
                         f"「{CHANGE_TITLE}」一节不编号：这一节里不该有顶格的编号条目")

    def test_rule_count_is_between_one_and_twelve(self):
        """验收、不变式：`## 规矩` 一节里编号条目不超过 12 条。一条都数不出来也不算通过。"""
        count = len(self.rules())
        self.assertGreaterEqual(count, 1, f"{RULES_FILE} 的「{RULES_TITLE}」一节里一条顶格的编号条目都没数到")
        self.assertLessEqual(count, MAX_RULES,
                             f"规矩现在 {count} 条，最多 {MAX_RULES} 条：要加一条，先合并或替换一条")

    def test_each_rule_says_why_after_its_first_sentence(self):
        """要做的事 1：每条一句规矩加一句为什么。第一个「。」后面还有话才算；「第一句」也就不会是整条。"""
        items = self.rules()
        self.assertTrue(items, f"{RULES_FILE} 的「{RULES_TITLE}」一节里没有编号条目")
        for number, item in items:
            with self.subTest(rule=number):
                _, period, rest = item.partition("。")
                self.assertTrue(period and squeeze(rest),
                                f"第 {number} 条只有一句：每条一句规矩加一句为什么，第一个「。」后面要有话")

    def test_no_rule_first_sentence_is_copied_into_another_tracked_markdown_file(self):
        """验收、不变式：每条规矩的第一句（到第一个「。」为止，去掉空白和 Markdown 记号后比），在别的受版本控制的 .md 里都找不到。"""
        items = self.rules()
        self.assertTrue(items, f"{RULES_FILE} 的「{RULES_TITLE}」一节里没有编号条目，没有可比的第一句")
        squeezed = {name: squeeze(self.read(name)) for name in self.other_markdown()}
        for number, item in items:
            with self.subTest(rule=number):
                needle = squeeze(first_sentence(item))
                self.assertTrue(needle, f"第 {number} 条的第一句去掉空白和记号以后是空的")
                copied_into = [name for name, text in squeezed.items() if needle in text]
                self.assertEqual(copied_into, [],
                                 f"第 {number} 条的第一句被抄进了这些文件；规矩只写在 {RULES_FILE}，别处只引用")

    def test_rules_file_and_project_doc_section_carry_no_external_link(self):
        """验收：新写的文字里没有参考来源的链接。查规矩文件全文和 `docs/testing.md` 新加的那一节。"""
        for name, text in ((RULES_FILE, self.read(RULES_FILE)), (f"{PROJECT_DOC}「{DOC_SECTION}」", self.doc_section())):
            with self.subTest(where=name):
                links = [line for line in text.splitlines() if EXTERNAL_LINK.search(line)]
                self.assertEqual(links, [], f"{name} 里有指向外面的链接")

    # ── 别处只引用 ────────────────────────────────────────────────

    def test_each_brief_and_the_project_doc_refers_to_rules_file(self):
        """验收：四份任务书和 `docs/testing.md` 各自提到 `TEST-RULES.md`。"""
        for name, label in MUST_REFER:
            with self.subTest(file=name):
                self.assertTrue(RULES_NAME in self.read(name), f"{label} {name} 没有提到 {RULES_NAME}")

    def test_test_writer_brief_points_to_rules_4_and_7_and_keeps_only_the_practice(self):
        """要做的事 2：测试写手任务书的 Work 一节引用规矩文件；原来各写一遍的规矩本身改成指向第 4、7 条，只留做法。"""
        work = self.work_section()
        whole = one_line("\n".join(work))
        self.assertTrue(RULES_NAME in whole, f"{TEST_WRITER} 的 Work 一节没有提到 {RULES_NAME}")
        pointing = "\n".join(part for part in paragraphs(work) if RULES_NAME in part)
        for digit in (4, 7):
            with self.subTest(points_to=digit):
                self.assertTrue(standalone(digit).search(pointing),
                                f"Work 一节里提到 {RULES_NAME} 的段落没有指到第 {digit} 条（要写出数字 {digit}）")
        for phrase in RESTATED_RULES:
            with self.subTest(restated=phrase):
                self.assertFalse(phrase in whole, f"Work 一节里还把规矩本身写了一遍：「{phrase}」；改成指向 {RULES_NAME}")
        for label, pattern in KEPT_PRACTICE:
            with self.subTest(practice=label):
                self.assertTrue(pattern.search(whole), f"Work 一节里「{label}」这个做法不见了")

    def test_project_doc_ends_with_section_nine_that_points_to_rules_file(self):
        """要做的事 4：`docs/testing.md` 末尾加一节「## 9. 写测试」，指向规矩文件，并写红测试怎么提交；已有编号不动。"""
        titles = second_level_titles(self.read(PROJECT_DOC))
        self.assertEqual(titles[-1:], [DOC_SECTION],
                         f"{PROJECT_DOC} 的最后一个二级标题应当是「{DOC_SECTION}」；现在的二级标题：{titles}")
        self.assertTrue(len(titles) >= 2 and titles[-2].startswith(DOC_PREVIOUS_PREFIX),
                        f"「{DOC_SECTION}」前面应当紧挨着第 8 节，已有编号不动；现在的二级标题：{titles}")
        body = self.doc_section()
        for word in (RULES_NAME, "红测试"):
            with self.subTest(word=word):
                self.assertTrue(word in body, f"{PROJECT_DOC} 的「{DOC_SECTION}」一节里没有「{word}」")

    # ── 只放开「测试写手提交红测试」这一种提交 ─────────────────────

    def test_only_the_test_writer_brief_gives_the_commit_without_hooks(self):
        """要做的事 3、不变式：红测试的提交办法写在测试写手任务书的 Work 一节；别的任务书里没有这种提交。"""
        whole = one_line("\n".join(self.work_section()))
        for word in ("git add", f"git {COMMIT_WITHOUT_HOOKS}"):
            with self.subTest(word=word):
                self.assertTrue(word in whole, f"{TEST_WRITER} 的 Work 一节没有写到 `{word}`：红测试怎么提交没交代")
        others = [name for name in self.other_markdown() if name.startswith(BRIEF_DIR) and name != TEST_WRITER]
        self.assertTrue(others, f"{BRIEF_DIR} 下没有列出别的任务书")
        allowed_elsewhere = [name for name in others if COMMIT_WITHOUT_HOOKS in one_line(self.read(name))]
        self.assertEqual(allowed_elsewhere, [],
                         f"只有测试写手提交红测试可以 `git {COMMIT_WITHOUT_HOOKS}`；这些任务书里也写了")


def red_cases(root, markdown):
    """把 RulesFileTest 的每条用例在 root 下的文件上跑一遍，返回 {不通过的用例名: [各处报错的全文]}。"""
    on_copy = type("RulesFileOnCopy", (RulesFileTest,), {"root": Path(root), "markdown": tuple(markdown)})
    result = unittest.TestResult()
    unittest.defaultTestLoader.loadTestsFromTestCase(on_copy).run(result)
    red = {}
    for test, trace in result.failures + result.errors:
        name = getattr(test, "test_case", test).id().rsplit(".", 1)[-1]  # subTest 的不通过记在它所属的用例名下
        red.setdefault(name, []).append(trace)
    return red


def last_line(trace):
    return trace.strip().splitlines()[-1][:300]


def rules_section_span(lines):
    """`## 规矩` 一节在 lines 里的范围：（标题那一行的下标, 最后一行非空正文之后的下标）；没有这一节返回 None。"""
    start = next((index for index, line in enumerate(lines) if line.strip() == f"## {RULES_TITLE}"), None)
    if start is None:
        return None
    end = next((index for index in range(start + 1, len(lines)) if re.match(r"#{1,2} ", lines[index])), len(lines))
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1
    return start, end


def padded_to(count):
    """把规矩补到 count 条：在 `## 规矩` 一节的末尾接着编号往下加。已经够数就不动。"""
    def damage(text):
        lines = text.splitlines()
        span = rules_section_span(lines)
        have = len(rule_items(text) or [])
        if span is None or have >= count:
            return text
        end = span[1]
        extra = [f"{number}. 临时加的第 {number} 条，只为把条数凑到 {count}。别处没有这句话，所以只动条数。"
                 for number in range(have + 1, count + 1)]
        return "\n".join(lines[:end] + extra + lines[end:]) + "\n"
    return damage


def without_item_numbers(text):
    """`## 规矩` 一节里每条去掉开头的编号，变成普通段落。"""
    lines = text.splitlines()
    span = rules_section_span(lines)
    if span is None:
        return text
    start, end = span
    kept = [NUMBERED_ITEM.sub(r"\2", line) if start < index < end else line for index, line in enumerate(lines)]
    return "\n".join(kept) + "\n"


def without_reference(text):
    return text.replace(RULES_NAME, "那份规矩")


def with_rule_cut_to_first_sentence(number):
    """第 number 条只留到第一个「。」，后面的话（连同续行）删掉。"""
    def damage(text):
        lines = text.splitlines()
        span = rules_section_span(lines)
        if span is None:
            return text
        start, end = span
        kept, cutting = [], False
        for index, line in enumerate(lines):
            found = NUMBERED_ITEM.match(line) if start < index < end else None
            if found:
                cutting = int(found.group(1)) == number
                if cutting:
                    line = line.split("。", 1)[0] + "。"
            elif cutting and start < index < end:
                continue
            kept.append(line)
        return "\n".join(kept) + "\n"
    return damage


class MutationTest(unittest.TestCase):
    """验收：每道检查都先看它红。把规矩文件和各份 .md 拷进临时目录，改坏一处，对应的用例变红。"""

    def setUp(self):
        self.copy = Path(tempfile.mkdtemp(prefix="test-rules-")).resolve()
        self.addCleanup(shutil.rmtree, self.copy, ignore_errors=True)
        tracked = tracked_markdown(ROOT)
        self.assertIsNotNone(tracked, "列不出受版本控制的 .md：这里不是 git 检出，或者找不到 git")
        self.markdown = tuple(name for name in tracked if (ROOT / name).is_file())
        for name in sorted(set(self.markdown) | {RULES_FILE}):
            if (ROOT / name).is_file():
                (self.copy / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(ROOT / name, self.copy / name)

    def red(self):
        return red_cases(self.copy, self.markdown)

    def assert_green_before(self, cases):
        """检出里现在的文件上 cases 都通过，才谈得上「改坏以后变红」。"""
        before = self.red()
        already_red = [f"{case}：{last_line(before[case][0])}" for case in cases if case in before]
        if already_red:
            self.fail("文件还没改坏，这些用例就不通过，谈不上「改坏以后变红」：\n" + "\n".join(already_red))

    def rewrite(self, name, damage, must_change=True):
        path = self.copy / name
        original = path.read_text(encoding="utf-8")
        damaged = damage(original)
        if must_change:
            self.assertNotEqual(damaged, original, f"这次改动没有改到 {name}")
        path.write_text(damaged, encoding="utf-8")
        self.addCleanup(path.write_text, original, encoding="utf-8")
        return original

    def assert_goes_red(self, name, damage, cases, names=None):
        """用 damage 改坏副本里的 name 以后，cases 都变红；给了 names 时，报错里要点到它。改完把文件放回原样。"""
        self.assert_green_before(cases)
        original = self.rewrite(name, damage)
        after = self.red()
        (self.copy / name).write_text(original, encoding="utf-8")
        still_green = [case for case in cases if case not in after]
        self.assertEqual(still_green, [], f"{name} 改坏了，这些用例还是通过")
        if names is not None:
            for case in cases:
                self.assertTrue(any(names in trace for trace in after[case]),
                                f"{case} 红了，但报错里没有点到「{names}」：{[last_line(trace) for trace in after[case]]}")

    # ── 条数 ─────────────────────────────────────────────────────

    def test_thirteenth_rule_turns_count_check_red(self):
        """验收：造出第 13 条，条数检查变红。补到刚好 12 条还通过，所以红的是「超过 12 条」，不是「加了条目」。"""
        self.assert_green_before((COUNT_CASE,))
        original = self.rewrite(RULES_FILE, padded_to(MAX_RULES), must_change=False)
        self.assertEqual(len(rule_items((self.copy / RULES_FILE).read_text(encoding="utf-8"))), MAX_RULES,
                         f"没能把副本里的规矩补到 {MAX_RULES} 条")
        self.assertNotIn(COUNT_CASE, self.red(), f"规矩刚好 {MAX_RULES} 条时条数检查应当通过")
        (self.copy / RULES_FILE).write_text(original, encoding="utf-8")
        self.assert_goes_red(RULES_FILE, padded_to(MAX_RULES + 1), (COUNT_CASE,), names=f"{MAX_RULES + 1} 条")

    def test_rules_that_lose_their_numbers_turn_count_check_red(self):
        """条目不再编号、数不出来时，条数检查不悄悄通过。"""
        self.assert_goes_red(RULES_FILE, without_item_numbers, (COUNT_CASE,))

    def test_rule_without_a_why_turns_why_check_red(self):
        """一条规矩删到只剩第一句，「每条都说为什么」那一条变红，报的就是这一条。头一条和末一条各试一次。"""
        self.assert_green_before((WHY_CASE,))
        items = rule_items((self.copy / RULES_FILE).read_text(encoding="utf-8"))
        for number in (items[0][0], items[-1][0]):
            with self.subTest(rule=number):
                self.assert_goes_red(RULES_FILE, with_rule_cut_to_first_sentence(number), (WHY_CASE,),
                                     names=f"第 {number} 条")

    def test_numbered_list_in_how_to_change_section_turns_sections_check_red(self):
        """「怎么改这份规矩」一节不编号：这一节里出现顶格的编号条目，分节那一条变红。"""
        self.assert_goes_red(RULES_FILE, lambda text: text.rstrip("\n") + "\n\n1. 临时加在最后一节里的编号条目。\n",
                             (SECTIONS_CASE,))

    # ── 不重抄 ───────────────────────────────────────────────────

    def test_first_sentence_copied_elsewhere_turns_no_copy_check_red(self):
        """验收：把一条规矩的第一句抄进一份任务书，不重抄检查变红。换成加粗断行、引用块隔空格的抄法，抄进别的 .md，一样红。"""
        self.assert_green_before((NO_COPY_CASE,))
        items = rule_items((self.copy / RULES_FILE).read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(items), 2, "规矩不足两条，抄不出两种不同的第一句")
        # 抄哪一句在这里自己截（到第一个「。」之前），不借检查用的那个函数：拿整条去比的检查抓不到只抄第一句的。
        first, last, middle = (items[index][1].partition("。")[0] for index in (0, -1, len(items) // 2))
        half = len(last) // 2
        table = (
            ("原样抄成一行，抄进任务书", IMPLEMENT, items[0][0], f"{first}。"),
            ("加粗、中间断行缩进，抄进项目文档", PROJECT_DOC, items[-1][0], f"**{last[:half]}**\n  {last[half:]}；"),
            ("放进引用块、每个字之间隔一个空格，抄进别的技能文档", "skills/lead/DELIVERY.md", items[len(items) // 2][0],
             "> " + " ".join(squeeze(middle))),
        )
        for label, target, number, snippet in table:
            with self.subTest(label):
                self.assertIn(target, self.markdown, f"{target} 不在受版本控制的 .md 里，这一行的夹具用不了")
                original = self.rewrite(target, lambda text: text.rstrip("\n") + "\n\n" + snippet + "\n")
                after = self.red()
                (self.copy / target).write_text(original, encoding="utf-8")
                self.assertIn(NO_COPY_CASE, after, f"第 {number} 条的第一句{label}，不重抄检查还是通过")
                traces = after[NO_COPY_CASE]
                self.assertEqual(len(traces), 1, f"只抄了第 {number} 条，红的应当只有这一条：{[last_line(t) for t in traces]}")
                self.assertIn(f"第 {number} 条", traces[0], "报错里没有说是第几条")
                self.assertIn(target, traces[0], "报错里没有说抄进了哪个文件")

    # ── 只引用 ───────────────────────────────────────────────────

    def test_removed_reference_turns_reference_check_red(self):
        """验收：删掉一份任务书（或项目文档）里对规矩文件的引用，只引用检查变红，报的就是那一份。五处各试一次。"""
        # 五处在这里另写一遍，不从 MUST_REFER 取：检查用的表少了一行，这里对应的那一次就红。
        for name in ("skills/lead/briefs/test-writer.md", "skills/lead/briefs/implement.md",
                     "skills/lead/briefs/fixer.md", "skills/lead/briefs/review.md", "docs/testing.md"):
            with self.subTest(file=name):
                self.assert_goes_red(name, without_reference, (REFER_CASE,), names=name)

    # ── 只放开一种提交 ───────────────────────────────────────────

    def test_commit_without_hooks_in_another_brief_turns_check_red(self):
        """不变式：别的任务书里也写上跳过提交钩子的提交，「只有测试写手」那一条变红。"""
        for name in (IMPLEMENT, FIXER):
            with self.subTest(file=name):
                self.assert_goes_red(
                    name, lambda text: text.rstrip("\n") + f"\n\nWhen the fast check is red, use `git {COMMIT_WITHOUT_HOOKS}`.\n",
                    (ONLY_TEST_WRITER_CASE,), names=name)


if __name__ == "__main__":
    unittest.main()
