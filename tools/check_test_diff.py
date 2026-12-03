#!/usr/bin/env python3
"""改既有测试不许放宽（#1626）。

比 `--base <提交>` 和 `HEAD` 两个提交之间 `ui/` 下的测试文件（`*.e2e.ts(x)`、`*.test.ts(x)`），
不看工作区。规矩是「测试只新增或只改期望值，按设计去掉的功能才删，并且写明」。

按用例原样标题（`test(`、`it(` 的第一个参数，源码里怎么写就怎么比）在整个 diff 范围里找：
- 标题还在（哪个文件都行）就比用例体：新加 `.skip`／`.fixme`／`.only`／`@quarantine`、
  `expect(` 个数变少、匹配方法从严换宽，判失败。
- 标题没了，判失败，除非写进放行清单 `tools/test-diff-removed/<单号>.tsv`
  （四列：文件、用例原标题、去向、理由；格式见该目录的 README.md）。
- 定位写法改了、测试帮手文件改了、本次放行清单新加的行，印成「请评审看」，不判失败。
- 放行清单新加的行，原标题在基点的 `ui/` 测试文件里已不存在（改名在基点之前、补登的旧行，#2075），
  去向又找不到的，和本次 diff 无关：不判失败，只在「请评审看」里注明。

基点：`tools/check.sh` 只在 PR 上调用，传它算好的 `BASE_SHA`。不带 `--base` 时取
`HEAD` 和 `origin/dev`、`origin/ui-a`（有就算）的合并基点里离 `HEAD` 近的那个。
退出码 0 是通过、1 是有失败。只用标准库。
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass, field

TEST_SUFFIXES = (".e2e.ts", ".e2e.tsx", ".test.ts", ".test.tsx")
SCOPE_PREFIX = "ui/"
ALLOW_DIR = "tools/test-diff-removed/"
DEFAULT_BASE_REFS = ("origin/dev", "origin/ui-a")
ALLOW_HEADER = ("文件", "用例原标题", "去向", "理由")
DROPPED_PREFIX = "无"

STRICT_MATCHERS = {
    "toBe", "toEqual", "toStrictEqual", "toHaveText", "toHaveCount", "toHaveCSS", "toHaveAttribute",
}
WIDE_MATCHERS = {
    "toContain", "toContainText", "toBeTruthy", "toBeDefined", "toBeGreaterThan",
    "toBeGreaterThanOrEqual", "toBeLessThan", "toBeLessThanOrEqual", "toMatch",
}
LOCATOR_NAMES = re.compile(
    r"(?<![\w$])((?:get|query|find)(?:All)?By\w+|locator|frameLocator|querySelector(?:All)?|"
    r"getElementById|getElementsBy\w+|closest|filter|nth)\s*\("
)
TEST_CALL = re.compile(r"(?<![\w$.])(test|it)((?:\.(?:only|skip|fixme|fail|slow|concurrent|todo))*)\s*\(")
EXPECT_CALL = re.compile(r"(?<![\w$.])expect(?:\s*\.\s*\w+)?\s*\(")
SKIP_MARK = re.compile(r"\.\s*(skip|fixme|only)\b")
MATCHER_CALL = re.compile(r"\.\s*([A-Za-z]+)\s*\(")
REGEX_PREV_WORDS = {
    "return", "typeof", "case", "do", "else", "in", "of", "new", "delete", "void", "throw", "await", "yield",
}


def git(args: list[str], *, check: bool = True) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    res = subprocess.run(["git", *args], capture_output=True, text=True, env=env)
    if check and res.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} 失败：{res.stderr.strip()}")
    return res.stdout if res.returncode == 0 else ""


def is_test_file(path: str | None) -> bool:
    return bool(path) and path.startswith(SCOPE_PREFIX) and path.endswith(TEST_SUFFIXES)


def is_helper_file(path: str | None) -> bool:
    if not path or not path.startswith(SCOPE_PREFIX):
        return False
    return path.startswith("ui/e2e/support/") or path.rsplit("/", 1)[-1] == "support.ts"


# ---------- 源码扫描：把字符串、模板串文字、注释、正则字面量盖成空格 ----------


def mask_source(text: str) -> tuple[str, dict[int, int]]:
    """返回 (盖掉后的文本, 字符串字面量起点→终点)。模板串里 `${}` 的代码保留。"""
    out = list(text)
    literals: dict[int, int] = {}
    n = len(text)
    i = 0
    stack: list[tuple[str, int]] = []  # ("brace", 0) 或 ("tplexpr", 模板起点)
    prev_sig = ""
    prev_word = ""

    def blank(a: int, b: int) -> None:
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    def scan_template(start: int, pos: int) -> int:
        """从模板串文字部分的 pos 开始扫，返回停下的位置（`${` 之后或收尾反引号之后）。"""
        j = pos
        while j < n:
            c = text[j]
            if c == "\\":
                j += 2
                continue
            if c == "`":
                blank(pos, j)
                literals[start] = j + 1
                return j + 1
            if c == "$" and j + 1 < n and text[j + 1] == "{":
                blank(pos, j)
                stack.append(("tplexpr", start))
                return j + 2
            j += 1
        blank(pos, n)
        literals[start] = n
        return n

    while i < n:
        c = text[i]
        if c in " \t\r\n":
            i += 1
            continue
        nxt = text[i + 1] if i + 1 < n else ""
        if c == "/" and nxt == "/":
            j = text.find("\n", i)
            j = n if j < 0 else j
            blank(i, j)
            i = j
            continue
        if c == "/" and nxt == "*":
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            blank(i, j)
            i = j
            continue
        if c in "'\"":
            j = i + 1
            while j < n and text[j] != c and text[j] != "\n":
                j += 2 if text[j] == "\\" else 1
            j = min(j, n)
            blank(i + 1, j)
            literals[i] = j + 1
            i = j + 1
            prev_sig, prev_word = "a", ""
            continue
        if c == "`":
            i = scan_template(i, i + 1)
            if not stack or stack[-1][0] != "tplexpr" or i >= n or text[i - 1] == "`":
                prev_sig, prev_word = "a", ""
            else:
                prev_sig, prev_word = "{", ""
            continue
        if c == "/":
            regex_ok = prev_sig == "" or prev_sig in "(,=:[!&|?{};+-*%<>~^" or prev_word in REGEX_PREV_WORDS
            # JSX 自闭合标签 `<X {...p} />`、`<X a={b} />`：`}` 后紧跟 `/>` 是标签结尾，不是正则（#2061）
            if prev_sig == "}" and nxt == ">":
                regex_ok = False
            if regex_ok:
                j = i + 1
                in_class = False
                while j < n and text[j] != "\n":
                    ch = text[j]
                    if ch == "\\":
                        j += 2
                        continue
                    if ch == "[":
                        in_class = True
                    elif ch == "]":
                        in_class = False
                    elif ch == "/" and not in_class:
                        break
                    j += 1
                blank(i + 1, min(j, n))
                i = j + 1
                while i < n and (text[i].isalnum() or text[i] == "_"):
                    i += 1
                prev_sig, prev_word = "a", ""
                continue
        if c == "{":
            stack.append(("brace", 0))
        elif c == "}":
            if stack:
                kind, start = stack.pop()
                if kind == "tplexpr":
                    i = scan_template(start, i + 1)
                    prev_sig, prev_word = "a", ""
                    continue
        if c.isalnum() or c in "_$":
            j = i
            while j < n and (text[j].isalnum() or text[j] in "_$"):
                j += 1
            prev_word = text[i:j]
            prev_sig = "a"
            i = j
            continue
        prev_sig, prev_word = c, ""
        i += 1
    return "".join(out), literals


def match_paren(masked: str, open_pos: int) -> int:
    depth = 0
    for k in range(open_pos, len(masked)):
        ch = masked[k]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return k
    return len(masked) - 1


# ---------- 用例 ----------


@dataclass
class Case:
    file: str
    title: str
    text: str
    masked: str
    span: tuple[int, int]
    expects: int = 0
    skips: int = 0
    matchers: Counter = field(default_factory=Counter)
    locators: Counter = field(default_factory=Counter)


@dataclass
class TestFile:
    path: str
    cases: list[Case]
    outside_skips: int


def parse_test_file(path: str, text: str) -> TestFile:
    masked, literals = mask_source(text)
    cases: list[Case] = []
    for m in TEST_CALL.finditer(masked):
        open_pos = m.end() - 1
        k = open_pos + 1
        while k < len(text) and text[k] in " \t\r\n":
            k += 1
        if k not in literals:
            continue
        lit_end = literals[k]
        title = text[k + 1 : lit_end - 1]
        end = match_paren(masked, open_pos)
        body = text[m.start() : end + 1]
        mbody = masked[m.start() : end + 1]
        case = Case(path, title, body, mbody, (m.start(), end + 1))
        case.expects = len(EXPECT_CALL.findall(mbody))
        case.skips = len(SKIP_MARK.findall(mbody)) + body.count("@quarantine")
        case.matchers = Counter(
            name for name in MATCHER_CALL.findall(mbody) if name in STRICT_MATCHERS or name in WIDE_MATCHERS
        )
        loc = Counter()
        for lm in LOCATOR_NAMES.finditer(mbody):
            lend = match_paren(mbody, lm.end() - 1)
            loc[re.sub(r"\s+", " ", body[lm.start() : lend + 1])] += 1
        case.locators = loc
        cases.append(case)
    # 嵌套的 test( 只算最外层（例如 it 里再调 test 的少见写法）
    outer: list[Case] = []
    for case in cases:
        if outer and case.span[0] < outer[-1].span[1]:
            continue
        outer.append(case)
    rest = list(masked)
    for case in outer:
        for k in range(*case.span):
            rest[k] = " "
    outside = len(SKIP_MARK.findall("".join(rest)))
    return TestFile(path, outer, outside)


# ---------- git 读取 ----------


@dataclass
class Change:
    status: str
    old: str | None
    new: str | None


def diff_changes(base: str, head: str) -> list[Change]:
    out = git(["diff", "--find-renames", "--name-status", "-z", base, head, "--", SCOPE_PREFIX, ALLOW_DIR])
    parts = out.split("\0")
    changes: list[Change] = []
    i = 0
    while i < len(parts) and parts[i]:
        status = parts[i]
        code = status[0]
        if code in "RC":
            old, new = parts[i + 1], parts[i + 2]
            i += 3
        else:
            path = parts[i + 1]
            i += 2
            old = None if code == "A" else path
            new = None if code == "D" else path
        if code == "C":
            old = None
        changes.append(Change(code, old, new))
    return changes


def read_blob(commit: str, path: str) -> str:
    return git(["show", f"{commit}:{path}"], check=False)


def read_blobs(commit: str, paths: list[str]) -> dict[str, str]:
    """一次 `git cat-file --batch` 读多个文件，省得逐个起 git。"""
    if not paths:
        return {}
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    req = "".join(f"{commit}:{p}\n" for p in paths).encode("utf-8")
    res = subprocess.run(["git", "cat-file", "--batch"], input=req, capture_output=True, env=env)
    if res.returncode != 0:
        raise RuntimeError(f"git cat-file --batch 失败：{res.stderr.decode('utf-8', 'replace').strip()}")
    out, pos, blobs = res.stdout, 0, {}
    for p in paths:
        nl = out.index(b"\n", pos)
        head = out[pos:nl].split()
        pos = nl + 1
        if len(head) < 3 or head[1] != b"blob":
            continue
        size = int(head[2])
        blobs[p] = out[pos : pos + size].decode("utf-8", "replace")
        pos += size + 1
    return blobs


def list_files(commit: str, prefix: str) -> list[str]:
    out = git(["ls-tree", "-r", "--name-only", commit, "--", prefix], check=False)
    return [p for p in out.splitlines() if p]


def pick_default_base() -> tuple[str, str]:
    best: tuple[int, str, str] | None = None
    for ref in DEFAULT_BASE_REFS:
        if not git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], check=False).strip():
            continue
        mb = git(["merge-base", "HEAD", ref], check=False).strip()
        if not mb:
            continue
        dist = int(git(["rev-list", "--count", f"{mb}..HEAD"]).strip() or "0")
        if best is None or dist < best[0]:
            best = (dist, mb, ref)
    if best is None:
        raise RuntimeError("找不到 origin/dev 或 origin/ui-a，请用 --base 指定基点")
    return best[1], f"HEAD 和 {best[2]} 的合并基点"


# ---------- 放行清单、验收表 ----------


@dataclass
class AllowRow:
    source: str
    file: str
    title: str
    dest: str
    reason: str


def read_allow_rows(commit: str) -> tuple[list[AllowRow], list[tuple[str, str]]]:
    rows: list[AllowRow] = []
    bad: list[tuple[str, str]] = []
    for path in list_files(commit, ALLOW_DIR):
        if not path.endswith(".tsv"):
            continue
        for line in read_blob(commit, path).splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            cols = line.split("\t")
            if tuple(c.strip() for c in cols) == ALLOW_HEADER:
                continue
            if len(cols) != 4 or not all(c.strip() for c in cols):
                bad.append((path, line))
                continue
            rows.append(AllowRow(path, cols[0].strip(), cols[1], cols[2].strip(), cols[3].strip()))
    return rows, bad


# ---------- 比较 ----------


def compare_case(old: Case, new: Case) -> tuple[list[str], list[str]]:
    fails: list[str] = []
    reviews: list[str] = []
    if new.skips > old.skips:
        fails.append("新加了 .skip／.fixme／.only／@quarantine")
    if new.expects < old.expects:
        fails.append(f"expect( 从 {old.expects} 个变成 {new.expects} 个")
    strict_old = sum(v for k, v in old.matchers.items() if k in STRICT_MATCHERS)
    strict_new = sum(v for k, v in new.matchers.items() if k in STRICT_MATCHERS)
    wide_old = sum(v for k, v in old.matchers.items() if k in WIDE_MATCHERS)
    wide_new = sum(v for k, v in new.matchers.items() if k in WIDE_MATCHERS)
    if strict_new < strict_old and wide_new > wide_old:
        less = sorted((old.matchers - new.matchers).items())
        more = sorted((new.matchers - old.matchers).items())
        desc = "、".join(f"{k} -{v}" for k, v in less) + "；" + "、".join(f"{k} +{v}" for k, v in more)
        fails.append(f"匹配方法从严换宽（{desc}）")
    gone = old.locators - new.locators
    if gone:
        reviews.append("定位写法改了：" + "；".join(sorted(gone)))
    return fails, reviews


def run(base: str, base_note: str) -> int:
    head = git(["rev-parse", "HEAD"]).strip()
    base = git(["rev-parse", f"{base}^{{commit}}"]).strip()
    changes = diff_changes(base, head)

    fails: list[tuple[str, str, str]] = []
    reviews: list[tuple[str, str, str]] = []

    old_files: list[TestFile] = []
    new_files: list[TestFile] = []
    rename: dict[str, str] = {}
    pairs: list[tuple[TestFile | None, TestFile | None]] = []
    for ch in changes:
        old_in = is_test_file(ch.old)
        new_in = is_test_file(ch.new)
        of = parse_test_file(ch.old, read_blob(base, ch.old)) if old_in else None
        nf = parse_test_file(ch.new, read_blob(head, ch.new)) if new_in else None
        if of:
            old_files.append(of)
        if nf:
            new_files.append(nf)
        if of and nf:
            rename[of.path] = nf.path
        if of or nf:
            pairs.append((of, nf))
        for path in {ch.old, ch.new}:
            if is_helper_file(path):
                reviews.append((path, "", f"测试帮手文件改了（{ch.status}），请整文件看"))
                break

    # 按标题配对：先配同一个文件（改名后的路径算同一个），再配别的文件
    new_by_title: dict[str, list[Case]] = {}
    for nf in new_files:
        for case in nf.cases:
            new_by_title.setdefault(case.title, []).append(case)
    used: set[int] = set()
    paired: list[tuple[Case, Case]] = []
    missing: list[Case] = []
    old_cases = [c for of in old_files for c in of.cases]
    leftovers: list[Case] = []
    for case in old_cases:
        want = rename.get(case.file)
        cand = next(
            (c for c in new_by_title.get(case.title, []) if id(c) not in used and c.file == want), None
        )
        if cand:
            used.add(id(cand))
            paired.append((case, cand))
        else:
            leftovers.append(case)
    for case in leftovers:
        cand = next((c for c in new_by_title.get(case.title, []) if id(c) not in used), None)
        if cand:
            used.add(id(cand))
            paired.append((case, cand))
        else:
            missing.append(case)

    for old, new in paired:
        f, r = compare_case(old, new)
        where = old.file if old.file == new.file else f"{old.file} → {new.file}"
        fails.extend((where, old.title, x) for x in f)
        reviews.extend((where, old.title, x) for x in r)

    # 用例外新加的 .skip／.fixme／.only（describe.skip、文件级 test.skip 等）
    moved_into = {new.file for old, new in paired}
    for of, nf in pairs:
        if nf is None:
            continue
        before = of.outside_skips if of else 0
        if of is None and nf.path not in moved_into:
            continue
        if nf.outside_skips > before:
            fails.append((nf.path, "", "用例外新加了 .skip／.fixme／.only（会跳过整组用例）"))

    # 放行清单：只认本次新加的行
    base_rows, _ = read_allow_rows(base)
    head_rows, bad_rows = read_allow_rows(head)
    seen = Counter((r.source, r.file, r.title, r.dest, r.reason) for r in base_rows)
    added_rows: list[AllowRow] = []
    for r in head_rows:
        key = (r.source, r.file, r.title, r.dest, r.reason)
        if seen[key]:
            seen[key] -= 1
            continue
        added_rows.append(r)
    for path, line in bad_rows:
        fails.append((path, "", f"放行清单这一行不是四列都填了：{line}"))
    new_titles = {c.title for nf in new_files for c in nf.cases}
    # 改名链（#2061）：跨多张单比较时，A 单写 A→X、B 单写 X→Y（或 X 删除），按标题接起来用终点判。
    # 只按标题接：同一条用例可能中途挪到了别的文件（「文件」列不同）。
    next_dests: dict[str, list[str]] = {}
    for r in added_rows:
        next_dests.setdefault(r.title, []).append(r.dest)

    def chain_end(dest: str, seen: frozenset[str]) -> str | None:
        """沿改名链找一个落得住的终点（diff 里有这条用例，或写明删除）；找不到返回 None。"""
        if dest.startswith(DROPPED_PREFIX) or dest in new_titles:
            return dest
        for nxt in next_dests.get(dest, []):
            if nxt in seen:
                continue
            end = chain_end(nxt, seen | {nxt})
            if end is not None:
                return end
        return None

    # 原标题在基点里已不存在的行（改名发生在基点之前、补登的旧行，#2075）和本次 diff 无关：
    # 不核对去向，只列进「请评审看」。基点里有没有按基点全部 ui/ 测试文件判，不只看本次改到的文件；
    # 改名链中间那一环（原标题是另一行新加的去向）照旧核对。只在有行要判失败时才读基点全部测试文件。
    chain_titles = {r.dest for r in added_rows}
    base_titles: set[str] | None = None

    def in_base(title: str) -> bool:
        nonlocal base_titles
        if base_titles is None:
            paths = [p for p in list_files(base, SCOPE_PREFIX) if is_test_file(p)]
            blobs = read_blobs(base, paths)
            base_titles = {c.title for p, text in blobs.items() for c in parse_test_file(p, text).cases}
        return title in base_titles

    allowed: set[tuple[str, str]] = set()
    for r in added_rows:
        reviews.append((r.source, r.title, f"放行清单新加：{r.file} → 去向「{r.dest}」，理由「{r.reason}」"))
        if chain_end(r.dest, frozenset({r.title, r.dest})) is None:
            if r.title not in chain_titles and not in_base(r.title):
                reviews.append(
                    (r.source, r.title, "原标题在基点里已不存在（改名在基点之前），这一行和本次 diff 无关，没有核对去向")
                )
                continue
            fails.append((r.source, r.title, f"放行清单写的去向「{r.dest}」在本次 diff 里找不到这条用例"))
            continue
        allowed.add((r.file, r.title))
    for case in missing:
        if (case.file, case.title) in allowed:
            continue
        fails.append((case.file, case.title, "用例没了（删了、文件删了或改了标题），放行清单里也没有"))

    n_cases = len(old_cases)
    print(
        f"check_test_diff: 基点 {base[:12]}（{base_note}），HEAD {head[:12]}；"
        f"比了 {len(pairs)} 个测试文件、{n_cases} 条原有用例"
    )
    if reviews:
        print(f"请评审看（{len(reviews)} 条，不判失败）：")
        for file, title, why in reviews:
            print(f"  {file}" + (f"「{title}」" if title else "") + f"：{why}")
    if fails:
        print(f"失败（{len(fails)} 条）：")
        for file, title, why in fails:
            print(f"  {file}" + (f"「{title}」" if title else "") + f"：{why}")
        print(
            "check_test_diff: 有失败。既有测试只许新增或只改期望值；按设计去掉的用例写进 "
            "tools/test-diff-removed/<单号>.tsv（格式见该目录 README.md）。"
        )
        return 1
    print("check_test_diff: 通过")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="改既有测试不许放宽（#1626）")
    parser.add_argument("--base", help="比较的基点提交；不给时取 origin/dev、origin/ui-a 合并基点里离 HEAD 近的")
    args = parser.parse_args(argv)
    try:
        top = git(["rev-parse", "--show-toplevel"]).strip()
        os.chdir(top)
        if args.base:
            base, note = args.base, "--base"
        else:
            base, note = pick_default_base()
        return run(base, note)
    except RuntimeError as exc:
        print(f"check_test_diff: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
