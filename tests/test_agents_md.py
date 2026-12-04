"""规矩文件的测试（#18、#44）：`AGENTS.md` 写明这是公开仓库，`CLAUDE.md` 只引入它，三个文件里和现状对不上的说法去掉；
跳过提交钩子只留一个例外（测试写手提交先写的红测试），做法写在「提交前检查与整套检查」一节，推送不许跳过。

查的是仓库根下的 `AGENTS.md`、`CLAUDE.md`、`README.md` 本身，不打桩。`RuleFilesTest.root` 指向哪个目录，
就查那个目录下的这三个文件；`MutationTest` 把三个文件拷进临时目录、改坏一处，再把 `RuleFilesTest` 整个跑一遍，
看对应的用例是不是变红。
"""

import difflib
import re
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RULE_FILES = ("AGENTS.md", "CLAUDE.md", "README.md")

PUBLIC_TITLE = "这是公开仓库"

# #18「要做的事」第 1 条给的原文，标题和正文不增不减。以后要改这一节的写法，在同一张单里连这里一起改。
# #44 只在「不用 `--no-verify`」后面加了括号里的唯一例外（RED_TEST_EXCEPTION），其余各句没动。
APPROVED_SECTION = """\
## 这是公开仓库

这个仓库在 GitHub 上是公开的。在这里写下的每个字当场公开，删掉也收不回：文件内容、提交说明、分支名、标签名、工单、评论、合并请求、检查日志。

- 不写：任何人的原话、真名、邮箱、账号名；机器名、内网地址、带用户名的路径；客户名、别的项目和别的仓库的名字；密钥、令牌、密码。
- 要举例就用虚构的：`example.com`、`<用户>`、`<主机>`、「一个令牌」。测试数据一律由程序生成，不拷真实的日志、对话和别处的样本。
- 工单和评论里的出处只写 `来源：R<编号>`。
- 不往工单、评论、合并请求里传图片和截图：图片过不了扫描，写文字结论即可。
- 提交、推送、发文字时各有一道检查。被拦下说明写法有问题：照提示改写再发。不用 `--no-verify`（唯一例外：测试写手提交先写的红测试，做法见「提交前检查与整套检查」；推送不许跳过），不换钩子目录，不绕过 `gh` 和 `git` 的拦截，不在 GitHub 网页上直接改文件。
- 只在分给你的工作树里写。不读凭据文件，不碰正在运行的看板和它的状态目录。
- 发现已经有东西漏出去：立刻停手，告诉领队，不自己悄悄删。
"""

# #44：跳过提交钩子的写法在 AGENTS.md 里只许出现在两处，各占一行。
NO_VERIFY = "--no-verify"
CHECKS_TITLE = "提交前检查与整套检查"
# 公开仓库一节里加的那个括号，和括号里说推送的半句。
RED_TEST_EXCEPTION = "（唯一例外：测试写手提交先写的红测试，做法见「提交前检查与整套检查」；推送不许跳过）"
PUSH_HALF = "；推送不许跳过"
# 两处都要写明：只限测试写手提交红测试。
ONLY_FOR = ("测试写手", "红测试")
# 两处都要写明：推送不许跳过。「推送」和「跳过」在同一句里，中间带着「不」。
PUSH_NOT_SKIPPED = re.compile(r"推送[^。；]*?不[^。；]*?跳过")
# 「提交前检查与整套检查」那一条要写出的两道闸的命令。
GATE_COMMANDS = ("python3 -I tools/privacy_gate.py", "python3 -I tools/secret_gate.py")

# 验收点名的 12 个词：这一节里每个至少出现一次。
MUST_NAME = (
    "原话", "邮箱", "账号名", "机器名", "内网地址", "带用户名的路径",
    "客户名", "别的项目", "密钥", "图片", "--no-verify", "来源：R",
)

# 领队的任务书按这几个名字找小节，不改名。
KEPT_HEADINGS = ("## 交付设定", "### 新页面 `ui/`", "## 领队技能 `skills/lead/`")

LANGUAGE_RULE = "回复用户一律用简体中文"
IMPORT_LINE = "@AGENTS.md"

# 井号后面跟四位及以上数字：旧仓库的单号，公开仓库里没有这些号。
OLD_ISSUE_NUMBER = re.compile(r"#[0-9]{4,}")

# 第 7 条点名要删的 7 处：旧单号，和它所在的那一条。
OLD_NUMBER_SITES = (
    ("#1796", "「CI 失败看日志」那一条"),
    ("#1712", "「合入后以 main 上 push 触发的 CI 为准」那一条"),
    ("#1841", "「工人不跑 orcboard restart」那一条"),
    ("#1472", "「改动只在领队路径里」那一条，lead-slow 和 test 并行那半句"),
    ("#2725", "「改动只在领队路径里」那一条，drive 整个跳过那半句"),
    ("#2726", "「改动不碰领队路径」那一条"),
    ("#1709", "「main 的 push 和每天的兜底整套」那一条"),
)

# 删括号里的单号时删坏了的样子：空括号，或者括号边上悬着的标点。
BRACKET_LEFTOVER = re.compile(r"（\s*）|[，、；]\s*）|（\s*[，、；]")

FENCE_OPEN = re.compile(r" {0,3}(`{3,}|~{3,})")
LIST_MARKER = re.compile(r"(?:[-*+]|[0-9]+[.)])\s+")


def numbered_lines(text):
    """(行号, 行) 的列表，行号从 1 起。"""
    return list(enumerate(text.splitlines(), 1))


def plain_lines(text):
    """围栏代码块以外的 (行号, 行)。围栏本身和围栏里面的行都不算：写在代码块里的标题不是标题，`@路径` 也不会引入文件。"""
    kept, fence = [], None
    for number, line in numbered_lines(text):
        if fence is None:
            opened = FENCE_OPEN.match(line)
            if opened:
                fence = opened.group(1)
            else:
                kept.append((number, line))
        elif line.strip().startswith(fence) and not line.strip().strip(fence[0]):
            fence = None
    return kept


def headings(text, level):
    """level 级标题的 (行号, 标题文字)，代码块里的不算。"""
    prefix = "#" * level + " "
    return [(number, line[len(prefix):].strip()) for number, line in plain_lines(text) if line.startswith(prefix)]


def section(text, title):
    """标题是 title 的二级小节：(标题的行号, 小节之后第一行的行号, 小节的各行)。

    小节从标题那一行起，到下一个一级或二级标题之前；末尾的空行不算。没有这一节时返回 None，不止一节时取第一节。
    """
    lines = text.splitlines()
    plain = plain_lines(text)
    start = next((number for number, found in headings(text, 2) if found == title), None)
    if start is None:
        return None
    end = next((number for number, line in plain if number > start and re.match(r"#{1,2} ", line)), len(lines) + 1)
    body = lines[start - 1:end - 1]
    while body and not body[-1].strip():
        body.pop()
    return start, end, body


def rule_text(line):
    """一行规矩去掉缩进和列表记号以后的文字；空行是空串。"""
    stripped = line.strip()
    return LIST_MARKER.sub("", stripped, count=1) if LIST_MARKER.match(stripped) else stripped


class RuleFilesTest(unittest.TestCase):
    root = ROOT  # 被查的三个文件所在的目录
    maxDiff = None

    def read(self, name):
        path = self.root / name
        self.assertTrue(path.is_file(), f"{name} 不在")
        return path.read_text(encoding="utf-8")

    def public_section(self):
        found = section(self.read("AGENTS.md"), PUBLIC_TITLE)
        self.assertIsNotNone(found, f"AGENTS.md 里没有标题是「{PUBLIC_TITLE}」的一节")
        return found

    def assert_phrase_gone(self, name, phrase):
        hits = [(number, line) for number, line in numbered_lines(self.read(name)) if phrase in line]
        self.assertEqual(hits, [], f"{name} 里还有「{phrase}」（行号, 行）")

    def no_verify_line(self, title):
        """AGENTS.md 标题是 title 的一节里写到 `--no-verify` 的那一行；应当恰好一行。"""
        found = section(self.read("AGENTS.md"), title)
        self.assertIsNotNone(found, f"AGENTS.md 里没有标题是「{title}」的一节")
        lines = [line for line in found[2] if NO_VERIFY in line]
        self.assertEqual(len(lines), 1, f"「{title}」一节里写到 `{NO_VERIFY}` 的应当恰好一行，现在 {len(lines)} 行")
        return lines[0]

    # ── 「这是公开仓库」一节 ──────────────────────────────────────

    def test_public_section_exists_once(self):
        """验收：AGENTS.md 有标题是「这是公开仓库」的一节，而且只有一节。"""
        titles = [title for _, title in headings(self.read("AGENTS.md"), 2)]
        self.assertEqual(titles.count(PUBLIC_TITLE), 1,
                         f"AGENTS.md 里标题是「{PUBLIC_TITLE}」的二级小节应当恰好一节；现在的二级标题：{titles}")

    def test_public_section_comes_before_every_other_h2(self):
        """验收：「这是公开仓库」一节排在所有别的二级标题之前。"""
        titles = [title for _, title in headings(self.read("AGENTS.md"), 2)]
        self.assertTrue(titles, "AGENTS.md 里一个二级标题都没有")
        self.assertEqual(titles[0], PUBLIC_TITLE,
                         f"AGENTS.md 的第一个二级标题应当是「{PUBLIC_TITLE}」，现在是「{titles[0]}」；全部二级标题：{titles}")

    def test_public_section_names_what_must_not_be_written(self):
        """验收：这一节里 12 个点名的词每个至少出现一次。"""
        _, _, lines = self.public_section()
        body = "\n".join(lines)
        for word in MUST_NAME:
            with self.subTest(word=word):
                self.assertIn(word, body, f"「{PUBLIC_TITLE}」一节里没有「{word}」")

    def test_public_section_matches_approved_text(self):
        """验收：新的一节和工单给的原文逐字一致，不增不减。

        不变式「新的一节里不出现任何真实的名字、地址、路径」也由这一条守住：原文里举的例子都是虚构的。
        """
        _, _, lines = self.public_section()
        expected = APPROVED_SECTION.splitlines()
        if lines != expected:
            diff = "\n".join(difflib.unified_diff(expected, lines, "工单给的原文", "AGENTS.md 里的这一节", lineterm=""))
            self.fail(f"「{PUBLIC_TITLE}」一节和工单给的原文不一致：\n{diff}")

    def test_image_upload_rule_is_stated_only_in_public_section(self):
        """不变式（规矩只留一处）：不传图片和截图的规矩只在「这是公开仓库」一节里说一次，原来那一条删掉。"""
        text = self.read("AGENTS.md")
        found = section(text, PUBLIC_TITLE)
        inside = range(found[0], found[1]) if found else range(0)
        elsewhere = [(number, line) for number, line in numbered_lines(text)
                     if number not in inside and "传图片" in line]
        self.assertEqual(elsewhere, [], f"「{PUBLIC_TITLE}」一节以外还有说传图片的规矩（行号, 行）")
        _, _, lines = self.public_section()
        self.assertEqual(len([line for line in lines if "传图片" in line]), 1,
                         f"「{PUBLIC_TITLE}」一节里说传图片的规矩应当恰好一条")

    # ── 跳过提交钩子的唯一例外（#44）──────────────────────────────

    def test_no_verify_is_written_in_exactly_two_places(self):
        """验收：AGENTS.md 里 `--no-verify` 出现两处，一处在公开仓库一节（例外），一处在提交前检查一节（做法）。

        和合入后确认的命令是同一个数法：写到它的行恰好两行。别的小节里再出现，就是多放开了一种跳过。
        """
        text = self.read("AGENTS.md")
        spans = {title: section(text, title) for title in (PUBLIC_TITLE, CHECKS_TITLE)}
        for title, found in spans.items():
            self.assertIsNotNone(found, f"AGENTS.md 里没有标题是「{title}」的一节")
        where = []
        for number, line in numbered_lines(text):
            if NO_VERIFY in line:
                inside = [title for title, found in spans.items() if found[0] <= number < found[1]]
                where.append(inside[0] if inside else f"别处（第 {number} 行）")
        self.assertEqual(where, [PUBLIC_TITLE, CHECKS_TITLE],
                         f"AGENTS.md 里写到 `{NO_VERIFY}` 的应当恰好两行：「{PUBLIC_TITLE}」一行、「{CHECKS_TITLE}」一行")

    def test_both_no_verify_places_allow_only_test_writer_red_tests_and_no_skipped_push(self):
        """验收：两处都写明只限测试写手提交红测试、推送不许跳过。"""
        for title in (PUBLIC_TITLE, CHECKS_TITLE):
            line = self.no_verify_line(title)
            for word in ONLY_FOR:
                with self.subTest(section=title, word=word):
                    self.assertTrue(word in line, f"「{title}」一节写到 `{NO_VERIFY}` 的那一行没有「{word}」")
            with self.subTest(section=title, says="推送不许跳过"):
                self.assertTrue(PUSH_NOT_SKIPPED.search(line),
                                f"「{title}」一节写到 `{NO_VERIFY}` 的那一行没有写明推送不许跳过")

    def test_checks_section_gives_both_gate_commands_for_the_red_test_commit(self):
        """要做的事 4：「提交前检查与整套检查」一节加一条，写出提交红测试之前要手动跑的两道闸的命令。"""
        line = self.no_verify_line(CHECKS_TITLE)
        self.assertTrue(line.startswith("- "), f"「{CHECKS_TITLE}」一节里的做法应当是顶格的一条（以「- 」开头）")
        for command in GATE_COMMANDS:
            with self.subTest(command=command):
                self.assertTrue(command in line, f"「{CHECKS_TITLE}」一节的做法里没有写出命令 `{command}`")

    # ── CLAUDE.md ────────────────────────────────────────────────

    def test_claude_md_imports_agents_md(self):
        """验收：CLAUDE.md 里有一行整行就是 `@AGENTS.md`。写在代码块里的不算，那样不会引入文件。"""
        lines = [line for _, line in plain_lines(self.read("CLAUDE.md"))]
        self.assertIn(IMPORT_LINE, lines, f"CLAUDE.md 里没有整行就是 {IMPORT_LINE} 的一行（代码块里的不算）")

    def test_language_rule_lives_only_in_agents_md(self):
        """验收：CLAUDE.md 里没有「回复用户一律用简体中文」这句；语言那一条只留在 AGENTS.md。"""
        self.assertIn(LANGUAGE_RULE, self.read("AGENTS.md"), "语言那一条应当留在 AGENTS.md")
        self.assert_phrase_gone("CLAUDE.md", LANGUAGE_RULE)

    def test_claude_md_repeats_no_rule_from_agents_md(self):
        """不变式（规矩只留一处）：CLAUDE.md 不重复 AGENTS.md 里的任何一条。标题不算规矩。"""
        rules = {rule_text(line) for line in self.read("AGENTS.md").splitlines()} - {""}
        repeated = [(number, line) for number, line in numbered_lines(self.read("CLAUDE.md"))
                    if not line.lstrip().startswith("#") and rule_text(line) in rules]
        self.assertEqual(repeated, [], "CLAUDE.md 里有和 AGENTS.md 一样的规矩（行号, 行）")

    # ── 旧单号 ───────────────────────────────────────────────────

    def test_no_old_issue_numbers_in_agents_md(self):
        """验收：AGENTS.md 里没有井号后面跟四位及以上数字的写法。"""
        hits = [(number, found.group()) for number, line in numbered_lines(self.read("AGENTS.md"))
                for found in OLD_ISSUE_NUMBER.finditer(line)]
        self.assertEqual(hits, [], "AGENTS.md 里还有井号后面跟四位及以上数字的写法（行号, 写法）")

    def test_each_named_old_issue_number_is_removed(self):
        """第 7 条点名的 7 处旧单号各自删掉；删的是括号里的单号，不留下空括号或悬空的标点。"""
        lines = numbered_lines(self.read("AGENTS.md"))
        for old, where in OLD_NUMBER_SITES:
            with self.subTest(number=old):
                still_at = [number for number, line in lines if old in line]
                self.assertEqual(still_at, [], f"{where}里的 {old} 还在（行号）")
        with self.subTest("删完以后的括号"):
            leftovers = [(number, line) for number, line in lines if BRACKET_LEFTOVER.search(line)]
            self.assertEqual(leftovers, [], "AGENTS.md 里有空括号或括号边上悬空的标点（行号, 行）")

    # ── 「公开版暂不带测试」 ──────────────────────────────────────

    def test_agents_md_no_longer_says_public_version_ships_without_tests(self):
        """验收：AGENTS.md 里没有「公开版暂不带测试」。"""
        self.assert_phrase_gone("AGENTS.md", "公开版暂不带测试")

    def test_readme_no_longer_says_public_version_ships_without_tests(self):
        """验收：README.md 里没有「公开版暂不带测试」。"""
        self.assert_phrase_gone("README.md", "公开版暂不带测试")

    def test_readme_comment_no_longer_says_there_are_no_tests_to_run(self):
        """同一句过时的话换了个说法的那一处：README.md 命令旁的注释不再说「现在没有测试可跑」。"""
        self.assert_phrase_gone("README.md", "现在没有测试可跑")

    # ── 不改名的标题 ──────────────────────────────────────────────

    def test_three_section_headings_are_unchanged(self):
        """验收：「交付设定」「新页面 `ui/`」「领队技能 `skills/lead/`」三个标题原样还在，各一处。今天就成立，守的是不改名。"""
        lines = [line for _, line in plain_lines(self.read("AGENTS.md"))]
        for heading in KEPT_HEADINGS:
            with self.subTest(heading=heading):
                self.assertEqual(lines.count(heading), 1, f"AGENTS.md 里整行是「{heading}」的标题应当恰好一处")

    # ── 合入规矩合成一条（#118）────────────────────────────────────

    def test_agents_md_no_longer_forbids_touching_lead_and_board_together(self):
        """验收：AGENTS.md 里没有「一张单不同时改」这几个字。"""
        self.assert_phrase_gone("AGENTS.md", "一张单不同时改")

    def test_delivery_section_documents_hotfix_fast_track(self):
        """验收：「交付设定」一节里有一条同时含「急修」「直接对 `main`」「修隐私或安全的口子」「合回 `dev`」。"""
        found = section(self.read("AGENTS.md"), "交付设定")
        self.assertIsNotNone(found, "AGENTS.md 里没有标题是「交付设定」的一节")
        required = ("急修", "直接对 `main`", "修隐私或安全的口子", "合回 `dev`")
        matches = [
            line for line in found[2]
            if line.lstrip().startswith("- ") and all(token in line for token in required)
        ]
        self.assertTrue(matches, f"「交付设定」一节里没有同时包含 {'、'.join(required)} 的一条")


def red_cases(root):
    """把 RuleFilesTest 的每条用例在 root 下的三个文件上跑一遍，返回 {不通过的用例名: 第一条报错}。"""
    on_copy = type("RuleFilesOnCopy", (RuleFilesTest,), {"root": Path(root)})
    result = unittest.TestResult()
    unittest.defaultTestLoader.loadTestsFromTestCase(on_copy).run(result)
    red = {}
    for test, trace in result.failures + result.errors:
        name = getattr(test, "test_case", test).id().rsplit(".", 1)[-1]  # subTest 的不通过记在它所属的用例名下
        lines = trace.strip().splitlines()
        first = next((index for index, line in enumerate(lines) if re.match(r"\w*(Error|Exception)\b", line)), -1)
        red.setdefault(name, " ".join(lines[first:])[:300])
    return red


def without_public_section(text):
    found = section(text, PUBLIC_TITLE)
    if found is None:
        return text
    start, end, _ = found
    lines = text.splitlines(keepends=True)
    return "".join(lines[:start - 1] + lines[end - 1:])


def with_public_section_last(text):
    found = section(text, PUBLIC_TITLE)
    if found is None:
        return text
    start, end, body = found
    lines = text.splitlines()
    rest = "\n".join(lines[:start - 1] + lines[end - 1:]).rstrip("\n")
    return rest + "\n\n" + "\n".join(body) + "\n"


def without_import_line(text):
    return "".join(line for line in text.splitlines(keepends=True) if line.rstrip("\r\n") != IMPORT_LINE)


def with_import_line_in_code_block(text):
    return re.sub(rf"(?m)^{re.escape(IMPORT_LINE)}$", f"```\n{IMPORT_LINE}\n```", text)


def with_old_issue_number_back(text):
    return text.rstrip("\n") + "（#1234）\n"


def on_checks_no_verify_line(change):
    """改「提交前检查与整套检查」一节里写到 `--no-verify` 的那一行：change(那一行) 返回新的一行，返回 None 就是整行删掉。"""
    def damage(text):
        found = section(text, CHECKS_TITLE)
        if found is None:
            return text
        start, end, _ = found
        lines = text.splitlines()
        for index in range(start - 1, min(end - 1, len(lines))):
            if NO_VERIFY in lines[index]:
                changed = change(lines[index])
                lines[index:index + 1] = [] if changed is None else [changed]
                break
        return "\n".join(lines) + "\n"
    return damage


def with_no_verify_allowed_in_a_third_place(text):
    return text.rstrip("\n") + f"\n- 修复工人赶时间时也可以用 `{NO_VERIFY}`。\n"


class MutationTest(unittest.TestCase):
    """验收：评审把规矩文件改坏一处，看到测试变红。这里把同样的改动做在临时副本上，再把 RuleFilesTest 整个跑一遍。"""

    def setUp(self):
        self.copy = Path(tempfile.mkdtemp(prefix="agents-md-")).resolve()
        self.addCleanup(shutil.rmtree, self.copy, ignore_errors=True)
        for name in RULE_FILES:
            shutil.copyfile(ROOT / name, self.copy / name)

    def assert_goes_red(self, name, damage, cases):
        """仓库里现在的三个文件上 cases 都通过；用 damage 改坏副本里的 name 以后，cases 都变红。"""
        before = red_cases(self.copy)
        already_red = [f"{case}：{before[case]}" for case in cases if case in before]
        if already_red:
            self.fail("规矩文件还没改坏，这些用例就不通过，谈不上「改坏以后变红」：\n" + "\n".join(already_red))
        path = self.copy / name
        original = path.read_text(encoding="utf-8")
        damaged = damage(original)
        self.assertNotEqual(damaged, original, f"这次改动没有改到 {name}")
        path.write_text(damaged, encoding="utf-8")
        after = red_cases(self.copy)
        still_green = [case for case in cases if case not in after]
        self.assertEqual(still_green, [], f"{name} 改坏了，这些用例还是通过")

    def test_deleting_public_section_turns_tests_red(self):
        """验收：把新的一节整节删掉，测试变红。"""
        self.assert_goes_red("AGENTS.md", without_public_section, (
            "test_public_section_exists_once",
            "test_public_section_comes_before_every_other_h2",
            "test_public_section_names_what_must_not_be_written",
            "test_public_section_matches_approved_text",
        ))

    def test_deleting_import_line_turns_test_red(self):
        """验收：把 `@AGENTS.md` 那一行删掉，测试变红。"""
        self.assert_goes_red("CLAUDE.md", without_import_line, ("test_claude_md_imports_agents_md",))

    def test_adding_back_four_digit_issue_number_turns_test_red(self):
        """验收：加回一个四位单号，测试变红。"""
        self.assert_goes_red("AGENTS.md", with_old_issue_number_back, ("test_no_old_issue_numbers_in_agents_md",))

    def test_moving_public_section_below_another_h2_turns_test_red(self):
        """新的一节还在、但挪到别的二级标题后面，「排在最前」那一条变红。"""
        self.assert_goes_red("AGENTS.md", with_public_section_last,
                             ("test_public_section_comes_before_every_other_h2",))

    def test_import_line_inside_code_block_turns_test_red(self):
        """`@AGENTS.md` 那一行被包进代码块（不会引入文件），「引入」那一条变红。"""
        self.assert_goes_red("CLAUDE.md", with_import_line_in_code_block, ("test_claude_md_imports_agents_md",))

    # ── 跳过提交钩子的唯一例外（#44）──────────────────────────────

    def restore(self, name):
        shutil.copyfile(ROOT / name, self.copy / name)

    def test_dropping_red_test_exception_turns_tests_red(self):
        """验收：把公开仓库一节新加的例外那句删掉（回到一律不用），「逐字一致」和「两处都写明」变红。"""
        self.assert_goes_red("AGENTS.md", lambda text: text.replace(RED_TEST_EXCEPTION, ""), (
            "test_public_section_matches_approved_text",
            "test_both_no_verify_places_allow_only_test_writer_red_tests_and_no_skipped_push",
        ))

    def test_dropping_push_half_of_exception_turns_tests_red(self):
        """验收：例外那句里说推送不许跳过的半句删掉，「逐字一致」和「两处都写明」变红。"""
        self.assert_goes_red("AGENTS.md", lambda text: text.replace(PUSH_HALF, ""), (
            "test_public_section_matches_approved_text",
            "test_both_no_verify_places_allow_only_test_writer_red_tests_and_no_skipped_push",
        ))

    def test_dropping_red_test_commit_procedure_turns_tests_red(self):
        """「提交前检查与整套检查」一节里写做法的那一条整条删掉，「恰好两处」和「两道闸的命令」变红。"""
        self.assert_goes_red("AGENTS.md", on_checks_no_verify_line(lambda line: None), (
            "test_no_verify_is_written_in_exactly_two_places",
            "test_checks_section_gives_both_gate_commands_for_the_red_test_commit",
        ))

    def test_dropping_either_gate_command_from_procedure_turns_test_red(self):
        """做法那一条里两道闸的命令各删一次，「两道闸的命令」变红。"""
        # 两条命令在这里另写一遍，不从 GATE_COMMANDS 取：检查用的表少了一条，这里对应的那一次就红。
        for command in ("python3 -I tools/privacy_gate.py", "python3 -I tools/secret_gate.py"):
            with self.subTest(command=command):
                self.restore("AGENTS.md")
                self.assert_goes_red("AGENTS.md", on_checks_no_verify_line(lambda line: line.replace(command, "")),
                                     ("test_checks_section_gives_both_gate_commands_for_the_red_test_commit",))

    def test_dropping_push_rule_or_who_from_procedure_turns_test_red(self):
        """做法那一条里去掉「推送不许跳过」那半句，或者去掉「测试写手」「红测试」，「两处都写明」变红。"""
        table = (
            ("去掉推送那半句", lambda line: PUSH_NOT_SKIPPED.sub("", line)),
            ("不说是测试写手", lambda line: line.replace(ONLY_FOR[0], "工人")),
            ("不说是红测试", lambda line: line.replace(ONLY_FOR[1], "测试")),
        )
        for label, change in table:
            with self.subTest(label):
                self.restore("AGENTS.md")
                self.assert_goes_red(
                    "AGENTS.md", on_checks_no_verify_line(change),
                    ("test_both_no_verify_places_allow_only_test_writer_red_tests_and_no_skipped_push",))

    def test_allowing_no_verify_in_a_third_place_turns_test_red(self):
        """不变式（只放开这一种提交）：别的小节里再写一处可以用 `--no-verify`，「恰好两处」变红。"""
        self.assert_goes_red("AGENTS.md", with_no_verify_allowed_in_a_third_place,
                             ("test_no_verify_is_written_in_exactly_two_places",))

    # ── 合入规矩合成一条（#118）────────────────────────────────────

    def test_putting_back_no_joint_change_rule_turns_test_red(self):
        """验收：把 AGENTS.md 第 60 行的后半句加回去，新加的第一条变红。"""
        def put_back(text):
            return text.replace(
                "随整批发布进 `main`（见「交付设定」第一条）。",
                "随整批发布进 `main`；一张单不同时改领队技能和看板代码。",
            )

        self.assert_goes_red(
            "AGENTS.md", put_back,
            ("test_agents_md_no_longer_forbids_touching_lead_and_board_together",),
        )


if __name__ == "__main__":
    unittest.main()
