"""密钥闸扫文字靠的那个接口没变（#49 要做的事 6）。

提交说明、附注标签说明和推送的引用名的密钥检查（tools/secret_gate.py）不自己调 gitleaks 的 stdin 用法：它载入
skills/lead/scripts/gh_guard.py，调里面的 `run_gitleaks_stdin(binary, payload, rules)`。这里用 tools/secret_gate.py
自己的载入函数 `load_gh_guard()` 载入那个文件，核对密钥闸靠的几样都在、用法没变：

- `run_gitleaks_stdin` 的三个参数，名字和先后；
- `Refuse`（出错时抛的那一种）、`GITLEAKS_TEXT_LIMIT`（一次最多送多少字节）；
- 命中的 `StartLine` 从送进去的文字的第 1 行数起；没有命中时返回空表；gitleaks 出错、文字超过上限时抛 `Refuse`。

文件名以 `test_contract_` 开头、放在 tests/ 根下：只改领队技能的合并请求在根下只跑这一类（`tools/check.sh` 里根下的
领队与合约组）。以后有人单改 gh_guard.py 改坏了这个接口，合并请求上就能测到，不会等到合入以后每个检出的提交都被
提交说明钩子按出错拒掉。

不用真 gitleaks：gitleaks 是一个替身，照真 gitleaks 8.30.1 的样子往日志里写 `scanned ~N bytes`，把送进来的文字里带
记号的行按整份输入的行号（从 1 数）报成命中。记号是一串普通的字，不是密钥。

今天 tools/secret_gate.py 里还没有 `load_gh_guard()`，每一条都不通过，等实现。
"""

import importlib.util
import inspect
import shlex
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
GATE = ROOT / "tools" / "secret_gate.py"
GH_GUARD = ROOT / "skills" / "lead" / "scripts" / "gh_guard.py"

# 密钥闸的用例按这个数写的：单独一段说明超过 100,000 字节就扫不了（tests/test_secret_gate.py、tests/test_secret_sweep.py）。
TEXT_LIMIT = 100_000
# 替身不读规则；这是一份过得了 gh_guard.py 自查的规则文字（沿用默认规则）。
RULES = "[extend]\nuseDefault = true\n"
MARKER = "flagged-ledger-row"
MARKER_RULE = "contract-marker"

STUB_GITLEAKS = r'''import json
import sys

MODE = {mode!r}
MARKER = {marker!r}
RULE = {rule!r}

args = sys.argv[1:]
if args[:1] == ["version"]:
    print("8.30.1")
    sys.exit(0)
if args[:1] != ["stdin"]:
    sys.stderr.write("9:41AM FTL unknown usage\n")
    sys.exit(126)
if MODE == "fail":
    sys.stderr.write("9:41AM FTL unable to load gitleaks config, err: permission denied\n")
    sys.exit(1)


def value_of(name):
    for index, arg in enumerate(args):
        if arg == name and index + 1 < len(args):
            return args[index + 1]
        if arg.startswith(name + "="):
            return arg.split("=", 1)[1]
    return None


data = sys.stdin.buffer.read()
rows = data.decode("utf-8", "replace").split("\n")
found = [{{"RuleID": RULE, "StartLine": number, "EndLine": number, "File": "", "Match": "REDACTED", "Secret": "REDACTED"}}
         for number, row in enumerate(rows, 1) if MARKER in row]
sys.stderr.write("9:41AM INF scanned ~%d bytes (%.2f KB) in 1.2ms\n" % (len(data), len(data) / 1000))
sys.stdout.write(json.dumps(found) + "\n")
if found:
    sys.stderr.write("9:41AM WRN leaks found: %d\n" % len(found))
    sys.exit(int(value_of("--exit-code") or 1))
sys.stderr.write("9:41AM INF no leaks found\n")
sys.exit(0)
'''


def ledger_rows(count, flagged=()):
    """count 行普通的记录，末尾有换行；flagged 里的行号（从 1 数）那几行带着记号。"""
    rows = [f"- batch {number:05d}: moved {number % 97 + 3} rows from the first sheet to the second sheet"
            + (f" ({MARKER})" if number in flagged else "") for number in range(1, count + 1)]
    return ("\n".join(rows) + "\n").encode("utf-8")


class SecretGateStdinContractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="secret-gate-contract-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        for needed in (GATE, GH_GUARD):
            self.assertTrue(needed.is_file(), f"{needed.relative_to(ROOT)} 不在")
        spec = importlib.util.spec_from_file_location("secret_gate_under_contract", GATE)
        self.gate = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.gate)

    def guard(self):
        """用 tools/secret_gate.py 自己的载入函数载入 gh_guard.py。"""
        loader = getattr(self.gate, "load_gh_guard", None)
        if not callable(loader):
            self.fail("tools/secret_gate.py 里还没有载入 skills/lead/scripts/gh_guard.py 的函数 load_gh_guard()")
        try:
            return loader()
        except Exception as exc:  # noqa: BLE001 — 载入出什么错都算这一条不通过，不让它变成测试自己出错
            self.fail(f"secret_gate.load_gh_guard() 载入不了 skills/lead/scripts/gh_guard.py（{type(exc).__name__}）")

    def scanner(self, guard):
        scan = getattr(guard, "run_gitleaks_stdin", None)
        if not callable(scan):
            self.fail("skills/lead/scripts/gh_guard.py 里没有 run_gitleaks_stdin")
        return scan

    def refusal(self, guard):
        refuse = getattr(guard, "Refuse", None)
        if not (inspect.isclass(refuse) and issubclass(refuse, Exception)):
            self.fail("skills/lead/scripts/gh_guard.py 里没有 Refuse 这个异常")
        return refuse

    def stub(self, mode="scan"):
        directory = self.tmp / f"{mode}-bin"
        directory.mkdir(exist_ok=True)
        body = directory / "gitleaks_stub.py"
        body.write_text(STUB_GITLEAKS.format(mode=mode, marker=MARKER, rule=MARKER_RULE), encoding="utf-8")
        path = directory / "gitleaks"
        path.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(body))} \"$@\"\n", encoding="utf-8")
        path.chmod(0o755)
        return path

    def test_loader_loads_the_gh_guard_of_this_checkout(self):
        """载入的是这个检出里的 skills/lead/scripts/gh_guard.py（不是本机装在别处的那一份）。"""
        guard = self.guard()
        loaded = getattr(guard, "__file__", None)
        self.assertTrue(loaded and Path(loaded).resolve() == GH_GUARD.resolve(),
                        "secret_gate.load_gh_guard() 载入的不是这个检出里的 skills/lead/scripts/gh_guard.py")

    def test_run_gitleaks_stdin_takes_binary_payload_rules(self):
        """`run_gitleaks_stdin(binary, payload, rules)`：就这三个参数，名字和先后都不变，都能按位置给。"""
        parameters = inspect.signature(self.scanner(self.guard())).parameters
        self.assertEqual(list(parameters), ["binary", "payload", "rules"], "run_gitleaks_stdin 的参数变了")
        kinds = {name: parameter.kind for name, parameter in parameters.items()}
        positional = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        self.assertTrue(all(kind in positional for kind in kinds.values()), f"run_gitleaks_stdin 的参数要能按位置给：{kinds}")

    def test_refuse_and_the_text_limit_are_there(self):
        """`Refuse` 是一种异常；`GITLEAKS_TEXT_LIMIT` 是 100,000（密钥闸按它分几次送，单独一段超过它就退出 2）。"""
        guard = self.guard()
        self.refusal(guard)
        limit = getattr(guard, "GITLEAKS_TEXT_LIMIT", None)
        self.assertTrue(isinstance(limit, int) and not isinstance(limit, bool),
                        "skills/lead/scripts/gh_guard.py 里没有整数 GITLEAKS_TEXT_LIMIT")
        self.assertEqual(limit, TEXT_LIMIT, "GITLEAKS_TEXT_LIMIT 变了：密钥闸的用例是按 100,000 字节写的，要一起改")

    def test_start_line_of_a_hit_counts_from_the_first_line_of_the_payload(self):
        """用一个打 `scanned ~N bytes` 的 gitleaks 替身对一次命中的行号：送进去 8 行，第 3 行和第 7 行带记号，替身按整份
        输入的行号报命中；返回的 `StartLine` 是 3 和 7（从送进去的文字的第 1 行数起），规则名原样带回。"""
        guard = self.guard()
        scan = self.scanner(guard)
        payload = ledger_rows(8, flagged=(3, 7))
        rows = payload.decode("utf-8").split("\n")
        self.assertTrue(MARKER in rows[2] and MARKER in rows[6], "夹具不对：第 3 行和第 7 行应当带记号")
        try:
            findings = scan(self.stub(), payload, RULES)
        except Exception as exc:  # noqa: BLE001
            self.fail(f"run_gitleaks_stdin 没有交回命中，抛了 {type(exc).__name__}")
        self.assertTrue(isinstance(findings, list) and all(isinstance(item, dict) for item in findings),
                        "run_gitleaks_stdin 交回的应当是一张命中的表")
        self.assertEqual(sorted((item.get("RuleID"), item.get("StartLine")) for item in findings),
                         [(MARKER_RULE, 3), (MARKER_RULE, 7)], "命中的规则名或行号不对")

    def test_clean_text_returns_an_empty_list(self):
        """没有命中（替身的日志里有 `scanned ~N bytes`，N 大于 0）：返回空表。"""
        scan = self.scanner(self.guard())
        try:
            findings = scan(self.stub(), ledger_rows(8), RULES)
        except Exception as exc:  # noqa: BLE001
            self.fail(f"干净的文字应当返回空表，却抛了 {type(exc).__name__}")
        self.assertEqual(findings, [], "干净的文字应当返回空表")

    def test_failures_raise_refuse(self):
        """gitleaks 自己出错（写一行 FTL、退出 1）抛 `Refuse`；文字超过 `GITLEAKS_TEXT_LIMIT` 也抛 `Refuse`，不截断。
        对照：正好不超过上限的文字照常扫。"""
        guard = self.guard()
        scan, refuse = self.scanner(guard), self.refusal(guard)
        row = b"- batch: moved a few rows from the first sheet to the second sheet\n"
        fits = row * (TEXT_LIMIT // len(row))
        too_long = fits + row
        self.assertLessEqual(len(fits), TEXT_LIMIT, "夹具不对")
        self.assertGreater(len(too_long), TEXT_LIMIT, "夹具不对")
        with self.subTest("gitleaks 自己出错"):
            with self.assertRaises(refuse):
                scan(self.stub("fail"), ledger_rows(8), RULES)
        with self.subTest("文字超过上限"):
            with self.assertRaises(refuse):
                scan(self.stub(), too_long, RULES)
        with self.subTest("对照：不超过上限"):
            try:
                findings = scan(self.stub(), fits, RULES)
            except Exception as exc:  # noqa: BLE001
                self.fail(f"不超过上限的文字应当照常扫，却抛了 {type(exc).__name__}")
            self.assertEqual(findings, [], "不超过上限的干净文字应当返回空表")


if __name__ == "__main__":
    unittest.main()
