"""规则拷贝和源头一致（#48 要做的事 4）。

密钥规则只有一份源头：仓库根的 `.gitleaks.toml`。领队工具装到别处时旁边没有这个仓库，所以它带一份逐字节相同的拷贝
`skills/lead/scripts/gitleaks.toml`，发工单和评论之前的密钥检查读的是这份拷贝。这里读两份文件按字节比，不一致就失败，
失败信息里写明怎么改。

文件名以 `test_contract_` 开头、放在 tests/ 根下：只改领队技能的合并请求和只改 `.gitleaks.toml` 的合并请求，`test` 任务
都会跑到它（`tools/check.sh` 里根下的领队与合约组）。

只有一条用例。它先拿 `.gitleaks.toml` 的真实内容造几份拷贝核对这把尺子自己准不准（一样的不报；差一个字节、换了换行、
缺了、是个链接都报，而且带着改法），再比检出里的两份文件。失败信息只说从第几个字节起不同、各有多少字节，不印文件内容。
"""

import os
import shutil
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / ".gitleaks.toml"
COPY = ROOT / "skills" / "lead" / "scripts" / "gitleaks.toml"
# 失败信息里的改法，照单子原样。
FIX = "改了 `.gitleaks.toml` 就把它原样拷到 `skills/lead/scripts/gitleaks.toml`"


def difference(source, copy):
    """两份文件按字节比：一样返回 None，不一样返回一句说明，末尾带改法。
    拷贝得是一份普通文件：领队工具装到别处时旁边没有这个仓库，指回源头的链接到了那边读不出东西。"""
    wanted = source.read_bytes()
    if copy.is_symlink():
        return f"skills/lead/scripts/gitleaks.toml 是个链接，不是一份拷贝：领队工具装到别处时它指的文件不在。{FIX}"
    if not copy.is_file():
        return ("还没有 skills/lead/scripts/gitleaks.toml：领队工具要带一份和 .gitleaks.toml 逐字节相同的规则拷贝。"
                f"{FIX}")
    got = copy.read_bytes()
    if got == wanted:
        return None
    at = next((index for index, (ours, theirs) in enumerate(zip(wanted, got)) if ours != theirs),
              min(len(wanted), len(got)))
    return (f"skills/lead/scripts/gitleaks.toml 和 .gitleaks.toml 不是逐字节相同：从第 {at + 1} 个字节"
            f"（第 {wanted[:at].count(bytes([10])) + 1} 行）起不同，.gitleaks.toml 有 {len(wanted)} 字节，"
            f"拷贝有 {len(got)} 字节。{FIX}")


class GitleaksCopyTest(unittest.TestCase):
    """要做的事 4；验收「拷贝一致」。"""

    def test_copy_beside_the_lead_scripts_is_byte_identical_to_the_repo_rules(self):
        """验收：`skills/lead/scripts/gitleaks.toml` 和 `.gitleaks.toml` 逐字节相同，这一条才通过；改拷贝的一个字节
        它就失败，失败信息里有那句改法。
        前半段是尺子的自查（今天就通过）：拿 `.gitleaks.toml` 的真实内容造拷贝，一样的不报，别的都报、都带改法。
        后半段比检出里的两份文件：今天还没有这份拷贝，不通过，等实现。"""
        rules = SOURCE.read_bytes()
        middle = len(rules) // 2
        self.assertGreater(len(rules), 1000, "夹具不对：.gitleaks.toml 应当是仓库那份完整的规则")
        self.assertIn(bytes([10]), rules[middle:], "夹具不对：.gitleaks.toml 的后一半里应当有换行")
        changed = rules[:middle] + bytes([rules[middle] ^ 1]) + rules[middle + 1:]
        copies = {
            "原样拷过去": (rules, False),
            "中间改了一个字节": (changed, True),
            "末尾多了一个换行": (rules + bytes([10]), True),
            "末尾少了一个字节": (rules[:-1], True),
            "换行改成了回车加换行": (rules.replace(bytes([10]), bytes([13, 10])), True),
            "前面多了一个 BOM": (bytes([0xEF, 0xBB, 0xBF]) + rules, True),
            "是空文件": (b"", True),
        }
        with tempfile.TemporaryDirectory(prefix="gitleaks-copy-") as scratch:
            scratch = Path(scratch)
            source = scratch / ".gitleaks.toml"
            shutil.copyfile(SOURCE, source)
            for index, (label, (data, differs)) in enumerate(copies.items()):
                with self.subTest(尺子的自查=label):
                    copy = scratch / f"copy-{index}" / "gitleaks.toml"
                    copy.parent.mkdir()
                    copy.write_bytes(data)
                    problem = difference(source, copy)
                    if not differs:
                        self.assertIsNone(problem, f"{label}：两份逐字节相同，不该报")
                    else:
                        self.assertIsNotNone(problem, f"{label}：两份不一样，要报出来")
                        self.assertIn(FIX, problem, f"{label}：失败信息里要有那句改法")
            with self.subTest(尺子的自查="没有这份拷贝"):
                problem = difference(source, scratch / "nowhere" / "gitleaks.toml")
                self.assertIn(FIX, problem or "", "没有拷贝：要报出来，失败信息里要有那句改法")
            with self.subTest(尺子的自查="拷贝的位置上是个指回源头的链接"):
                link = scratch / "link" / "gitleaks.toml"
                link.parent.mkdir()
                os.symlink(source, link)
                self.assertEqual(link.read_bytes(), rules, "夹具不对：顺着链接读到的应当就是源头的内容")
                self.assertIn(FIX, difference(source, link) or "",
                              "链接顺着读是一样的，可它不是拷贝：要报出来，失败信息里要有那句改法")

        with self.subTest(比的是="检出里的两份文件"):
            problem = difference(SOURCE, COPY)
            if problem:
                self.fail(problem)


if __name__ == "__main__":
    unittest.main()
