#!/usr/bin/env python3
"""检查界面文字有没有写回口语或官腔（规范见 docs/design/copy.md）。

抽出给人看的字符串，按 config/copy-words.json 的词表匹配禁用词，再和
基准上的同名文件比命中数：只许减少，不许变多。

基准默认是当前提交与 origin/main 的合并基点（没有 origin/main 时用 main），
即这条分支相对它分出的地方。`--baseline` 或环境变量 CHECK_COPY_BASELINE
指定了提交就直接用，不算合并基点。基准内容用 git show 读取，不切换分支，不改工作树。

CI 的 pull_request 检出的是合并提交：第一父是当时的 base，第二父是 PR head。
这种提交不在 base 上时，合并基点改为 PR head 与 base 分支的合并基点。
算不出合并基点就报错，不改用 base 的最新提交。只用标准库。
"""

import argparse
import ast
import bisect
import collections
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORDS_PATH = "config/copy-words.json"
DOC_PATH = "docs/design/copy.md"
ENV_BASELINE = "CHECK_COPY_BASELINE"
DEFAULT_BASELINE_REFS = ("origin/main", "main")

EXEMPT_RE = re.compile(r"copy-ok:\s*\S")
IDENT_RE = re.compile(r"[\w$]+")
# 这些关键字后面的 / 是正则的开始，不是除号。
JS_REGEX_AFTER = {
    "return", "typeof", "instanceof", "in", "of", "new", "delete", "void",
    "throw", "case", "do", "else", "yield", "await",
}
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
HTML_SCRIPT_RE = re.compile(r"(<script\b[^>]*>)(.*?)(</script\s*>)", re.S | re.I)
HTML_STYLE_RE = re.compile(r"(<style\b[^>]*>)(.*?)(</style\s*>)", re.S | re.I)
HTML_TAG_RE = re.compile(r"<[^>]*>")
HTML_ATTR_RE = re.compile(r"\b(?:title|aria-label|placeholder)\s*=\s*([\"'])(.*?)\1", re.S)
HTML_TEXT_RE = re.compile(r">([^<]+)<")
CSS_COMMENT_RE = re.compile(r"/\*.*?\*/", re.S)
CSS_CONTENT_RE = re.compile(r"content\s*:\s*(\"[^\"]*\"|'[^']*')")


class CheckError(Exception):
    """配置或文件有问题，检查无法进行。"""


class Rule:
    def __init__(self, bad, good, regex, note):
        self.bad = bad
        self.good = good
        self.regex = regex
        self.note = note


class Hit:
    def __init__(self, rel, line, rule, unit, matched):
        self.rel = rel
        self.line = line
        self.rule = rule
        self.unit = unit
        self.matched = matched

    @property
    def fingerprint(self):
        return (self.rule.bad, " ".join(self.unit.split()))


def load_rules(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CheckError(f"缺少词表 {path}")
    except json.JSONDecodeError as exc:
        raise CheckError(f"词表 JSON 格式错误：{exc}")
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not entries:
        raise CheckError("词表的 entries 必须是非空数组")
    rules, seen = [], set()
    for index, entry in enumerate(entries, 1):
        if not isinstance(entry, dict):
            raise CheckError(f"词表第 {index} 条：必须是对象")
        bad, good = entry.get("bad"), entry.get("good")
        if not isinstance(bad, str) or not bad:
            raise CheckError(f"词表第 {index} 条：bad 必须是非空字符串")
        if not isinstance(good, str) or not good:
            raise CheckError(f"词表第 {index} 条「{bad}」：good 必须是非空字符串")
        if bad in seen:
            raise CheckError(f"词表第 {index} 条：bad「{bad}」重复")
        seen.add(bad)
        pattern = entry.get("pattern", re.escape(bad))
        if not isinstance(pattern, str):
            raise CheckError(f"词表第 {index} 条「{bad}」：pattern 必须是字符串")
        try:
            regex = re.compile(pattern)
        except re.error as exc:
            raise CheckError(f"词表第 {index} 条「{bad}」：正则无效：{exc}")
        rules.append(Rule(bad, good, regex, entry.get("note", "")))
    return rules


def check_doc(root, rules):
    doc = root / DOC_PATH
    try:
        text = doc.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise CheckError(f"缺少规范文档 {DOC_PATH}")
    missing = [rule.bad for rule in rules if rule.bad not in text]
    if missing:
        raise CheckError(
            f"{DOC_PATH} 里找不到这些词表条目：{'、'.join(missing)}。词表和规范文档要一起改"
        )


def unit_of(raw, start):
    """命中所在的那段字：标签之外的一段文字，或者命中在标签里时就是那个标签。

    指纹只看这一段，同一个模板字符串里别的元素改了，这里的命中不受影响（#473 吃过这个亏）。
    """
    for tag in HTML_TAG_RE.finditer(raw):
        if tag.start() <= start < tag.end():
            return tag.group()
    left = raw.rfind(">", 0, start) + 1
    right = raw.find("<", start)
    return raw[left:right if right >= 0 else len(raw)]


def line_of(starts, offset):
    return bisect.bisect_right(starts, offset)


def mask(text, regex):
    return regex.sub(lambda m: re.sub(r"[^\n]", " ", m.group()), text)


def extract_js(src, base, starts):
    """返回 [(行号, 原文)]：JS 里的字符串和模板字面量片段，跳过注释和正则。"""
    pieces = []
    stack = []
    n = len(src)
    i = 0
    value_before = False

    def template(pos):
        start = pos
        while pos < n:
            ch = src[pos]
            if ch == "\\":
                pos += 2
            elif ch == "`":
                pieces.append((line_of(starts, base + start), src[start:pos]))
                return pos + 1, False
            elif src.startswith("${", pos):
                pieces.append((line_of(starts, base + start), src[start:pos]))
                stack.append("${")
                return pos + 2, True
            else:
                pos += 1
        pieces.append((line_of(starts, base + start), src[start:n]))
        return n, False

    while i < n:
        ch = src[i]
        if ch.isspace():
            i += 1
            continue
        if src.startswith("//", i):
            end = src.find("\n", i)
            i = n if end < 0 else end
            continue
        if src.startswith("/*", i):
            end = src.find("*/", i + 2)
            i = n if end < 0 else end + 2
            continue
        if ch in "\"'":
            j = i + 1
            while j < n and src[j] != ch and src[j] != "\n":
                j += 2 if src[j] == "\\" else 1
            pieces.append((line_of(starts, base + i + 1), src[i + 1:j]))
            i = j + 1
            value_before = True
            continue
        if ch == "`":
            i, in_expr = template(i + 1)
            value_before = not in_expr
            continue
        if ch == "{":
            stack.append("{")
            value_before = False
            i += 1
            continue
        if ch == "}":
            top = stack.pop() if stack else None
            if top == "${":
                i, in_expr = template(i + 1)
                value_before = not in_expr
            else:
                i += 1
                value_before = False
            continue
        if ch == "/":
            if value_before:
                i += 1
                value_before = False
                continue
            j = i + 1
            in_class = False
            while j < n and src[j] != "\n":
                c = src[j]
                if c == "\\":
                    j += 2
                    continue
                if c == "[":
                    in_class = True
                elif c == "]":
                    in_class = False
                elif c == "/" and not in_class:
                    break
                j += 1
            j += 1
            while j < n and src[j].isalpha():
                j += 1
            i = j
            value_before = True
            continue
        m = IDENT_RE.match(src, i)
        if m:
            value_before = m.group() not in JS_REGEX_AFTER
            i = m.end()
            continue
        value_before = ch in ")]"
        i += 1
    return pieces


def extract_css(text, base, starts):
    masked = mask(text, CSS_COMMENT_RE)
    return [
        (line_of(starts, base + m.start(1) + 1), m.group(1)[1:-1])
        for m in CSS_CONTENT_RE.finditer(masked)
    ]


def extract_html(text, starts):
    pieces = []
    for m in HTML_SCRIPT_RE.finditer(text):
        if re.search(r"\bsrc\s*=", m.group(1)):
            continue
        pieces.extend(extract_js(m.group(2), m.start(2), starts))
    for m in HTML_STYLE_RE.finditer(text):
        pieces.extend(extract_css(m.group(2), m.start(2), starts))
    masked = mask(mask(mask(text, HTML_COMMENT_RE), HTML_SCRIPT_RE), HTML_STYLE_RE)
    for m in HTML_TEXT_RE.finditer(masked):
        pieces.append((line_of(starts, m.start(1)), m.group(1)))
    for tag in HTML_TAG_RE.finditer(masked):
        for attr in HTML_ATTR_RE.finditer(tag.group()):
            offset = tag.start() + attr.start(2)
            pieces.append((line_of(starts, offset), attr.group(2)))
    return pieces


def extract_py(text, starts):
    tree = ast.parse(text)
    skip = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = node.body
            if body and isinstance(body[0], ast.Expr) and _is_str(body[0].value):
                skip.add(id(body[0].value))
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "re"
        ):
            skip.update(id(arg) for arg in node.args)
    return [
        (node.lineno, node.value)
        for node in ast.walk(tree)
        if _is_str(node) and id(node) not in skip
    ]


def _is_str(node):
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def find_hits(rel, text, rules, pieces):
    """返回 (命中列表, 豁免数)。同一段文字里重叠的命中只留最长的一个。"""
    lines = text.split("\n")
    hits, exempt = [], 0
    for line, raw in pieces:
        spans = []
        for rule in rules:
            for m in rule.regex.finditer(raw):
                if m.end() > m.start():
                    spans.append((m.start(), m.end(), rule))
        spans.sort(key=lambda s: (-(s[1] - s[0]), s[0]))
        accepted = []
        for span in spans:
            if all(span[1] <= a[0] or span[0] >= a[1] for a in accepted):
                accepted.append(span)
        for start, end, rule in sorted(accepted, key=lambda s: s[0]):
            hit_line = line + raw[:start].count("\n")
            source = lines[hit_line - 1] if 0 < hit_line <= len(lines) else ""
            if EXEMPT_RE.search(source):
                exempt += 1
                continue
            hits.append(Hit(rel, hit_line, rule, unit_of(raw, start), raw[start:end]))
    return hits, exempt


def iter_targets(root):
    targets = []
    targets.extend(path for path in root.glob("*.py") if path.is_file())
    ui_src = root / "ui" / "src"
    gen_dir = ui_src / "api" / "gen"
    if ui_src.is_dir():
        for path in ui_src.rglob("*.ts"):
            if path.is_file() and not path.is_relative_to(gen_dir):
                targets.append(path)
        for path in ui_src.rglob("*.tsx"):
            if path.is_file() and not path.is_relative_to(gen_dir):
                targets.append(path)
    yield from sorted(targets)


def pieces_of(rel, text):
    path = Path(rel)
    starts = [0] + [match.end() for match in re.finditer("\n", text)]
    if path.parent.as_posix() == "." and path.suffix == ".py":
        return extract_py(text, starts)
    if len(path.parts) >= 2 and path.parts[:2] == ("ui", "src") and path.suffix in (".ts", ".tsx"):
        if len(path.parts) >= 4 and path.parts[:4] == ("ui", "src", "api", "gen"):
            return None
        return extract_js(text, 0, starts)
    return None


def hits_in(rel, text, rules):
    pieces = pieces_of(rel, text)
    if pieces is None:
        return [], 0
    return find_hits(rel, text, rules, pieces)


def scan(root, rules):
    """返回 (命中列表, 豁免数, 扫描的相对路径)。"""
    all_hits, exempt_total, rels = [], 0, []
    for path in iter_targets(root):
        rel = path.relative_to(root).as_posix()
        rels.append(rel)
        hits, exempt = hits_in(rel, path.read_text(encoding="utf-8"), rules)
        all_hits.extend(hits)
        exempt_total += exempt
    return all_hits, exempt_total, rels


def git_env():
    """钩子会导出 GIT_DIR 等变量。带着它们跑 git -C，读到的就不是 --root。"""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["LANG"] = "C"
    env["LC_ALL"] = "C"
    return env


def git(root, args):
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            env=git_env(),
        )
    except FileNotFoundError:
        raise CheckError("基准取不到：找不到 git")


def commit_sha(root, rev):
    proc = git(root, ["rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"])
    if proc.returncode != 0:
        return None
    text = proc.stdout.decode().strip()
    return text or None


def merge_base_sha(root, left, right):
    proc = git(root, ["merge-base", left, right])
    if proc.returncode != 0:
        return None
    lines = [line.strip() for line in proc.stdout.decode().splitlines() if line.strip()]
    return lines[0] if lines else None


def is_ancestor(root, ancestor, descendant):
    """ancestor 是 descendant 的祖先或二者相同。对象缺失算否。"""
    proc = git(root, ["merge-base", "--is-ancestor", ancestor, descendant])
    return proc.returncode == 0


def head_parents(root):
    """HEAD 的父提交。提交对象里就有父 sha，浅克隆也能列出，但对象未必在本地。"""
    proc = git(root, ["rev-list", "--parents", "-n", "1", "HEAD"])
    if proc.returncode != 0:
        return []
    parts = proc.stdout.decode().split()
    return parts[1:]


def resolve_baseline(root, explicit):
    """返回 (git show 用的修订, 结果行里的名字)。

    取法：
    - 指定了 --baseline / CHECK_COPY_BASELINE：用那个提交，不算合并基点。
    - 否则 base 分支是 origin/main，没有这个引用时用 main。两个都没有就报错。
    - 普通提交：git merge-base HEAD <base>。这就是分支分出的地方。
      人在 base 上跑时，合并基点就是 HEAD，工作树和 HEAD 一致则通过。
    - 两个父、且第一父已在 base 上、第二父和 HEAD 都还不在 base 上：这是 CI
      pull_request 检出的临时合并（第一父是当时的 base，第二父是 PR head）。
      改用 git merge-base <PR head> <base>。用 HEAD 时，main 前进后合并基点
      是造这个合并时的 base；分支若更早分出，那个 base 已经带上 main 自己的改动。
    - 算不出合并基点：报错。不改用 base 的最新提交，也不算通过。
    """
    if explicit:
        if commit_sha(root, explicit) is None:
            raise CheckError(f"基准取不到：{explicit} 不存在")
        return explicit, explicit

    ref = None
    for candidate in DEFAULT_BASELINE_REFS:
        if commit_sha(root, candidate) is not None:
            ref = candidate
            break
    if ref is None:
        raise CheckError("基准取不到：origin/main 和 main 都不存在")

    head = commit_sha(root, "HEAD")
    if head is None:
        raise CheckError("基准取不到：HEAD 不存在")

    parents = head_parents(root)
    subject, subject_name = head, "HEAD"
    if (
        len(parents) == 2
        and is_ancestor(root, parents[0], ref)
        and not is_ancestor(root, parents[1], ref)
        and not is_ancestor(root, head, ref)
    ):
        subject, subject_name = parents[1], "PR head"

    fork = merge_base_sha(root, subject, ref)
    if fork is None:
        raise CheckError(
            f"基准取不到：算不出 {subject_name} 与 {ref} 的合并基点"
            f"（历史不够，或两边没有共同祖先）。不改用 {ref} 的最新提交"
        )
    if fork == commit_sha(root, ref):
        return ref, ref
    return fork, f"{fork}（与 {ref} 的合并基点）"


def baseline_text(root, ref, rel):
    proc = git(root, ["show", f"{ref}:{rel}"])
    if proc.returncode == 0:
        try:
            return proc.stdout.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise CheckError(f"基准 {ref}:{rel} 不是 UTF-8：{exc}")
    err = proc.stderr.decode("utf-8", errors="replace")
    if "does not exist in" in err or "exists on disk, but not in" in err:
        return None
    detail = err.strip() or f"git show 退出 {proc.returncode}"
    raise CheckError(f"读取基准 {ref}:{rel} 失败：{detail}")


def baseline_hits(root, ref, rels, rules):
    hits = []
    for rel in rels:
        text = baseline_text(root, ref, rel)
        if text is None:
            continue
        try:
            file_hits, _exempt = hits_in(rel, text, rules)
        except SyntaxError as exc:
            raise CheckError(f"基准 {ref}:{rel} 无法解析：{exc}")
        hits.extend(file_hits)
    return hits


def report_increased(current_hits, baseline_hits):
    """命中数变多的文件打印出来，并指出多出来的词。返回是否有这样的文件。"""
    current_count = collections.Counter(hit.rel for hit in current_hits)
    baseline_count = collections.Counter(hit.rel for hit in baseline_hits)
    increased = sorted(rel for rel, count in current_count.items() if count > baseline_count[rel])
    if not increased:
        return False
    print("check_copy: 界面文字的禁用词命中变多了（只许减少）：", file=sys.stderr)
    baseline_fp = collections.defaultdict(collections.Counter)
    for hit in baseline_hits:
        baseline_fp[hit.rel][hit.fingerprint] += 1
    for rel in increased:
        print(f"  {rel}：命中 {baseline_count[rel]} → {current_count[rel]}", file=sys.stderr)
        remaining = collections.Counter(baseline_fp[rel])
        for hit in sorted((item for item in current_hits if item.rel == rel), key=lambda item: item.line):
            if remaining[hit.fingerprint] > 0:
                remaining[hit.fingerprint] -= 1
                continue
            note = f"（{hit.rule.note}）" if hit.rule.note else ""
            print(
                f"    {rel}:{hit.line}: 「{hit.matched}」→ 建议「{hit.rule.good}」{note}：{' '.join(hit.unit.split())}",
                file=sys.stderr,
            )
    print(
        "改成书面写法；确需保留的，行尾写 `copy-ok: 原因`。详见 docs/design/copy.md。",
        file=sys.stderr,
    )
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description="检查界面文字的禁用词（docs/design/copy.md）")
    parser.add_argument("--root", type=Path, default=ROOT, help="仓库根目录，默认是本文件所在仓库")
    parser.add_argument(
        "--baseline",
        help="直接用这个提交当基准，不算合并基点（默认环境变量 CHECK_COPY_BASELINE；"
        "都没有时用和 origin/main 的合并基点，没有 origin/main 时用 main）",
    )
    args = parser.parse_args(argv)
    root = args.root.resolve()
    explicit = (args.baseline or os.environ.get(ENV_BASELINE) or "").strip() or None
    try:
        rules = load_rules(root / WORDS_PATH)
        check_doc(root, rules)
        hits, exempt, rels = scan(root, rules)
        ref, label = resolve_baseline(root, explicit)
        base_hits = baseline_hits(root, ref, rels, rules)
    except CheckError as exc:
        print(f"check_copy: {exc}", file=sys.stderr)
        return 2

    if report_increased(hits, base_hits):
        return 1
    print(
        f"check_copy: 扫描 {len(rels)} 个文件，命中 {len(hits)} 条"
        f"（基准 {label} {len(base_hits)} 条，豁免 {exempt} 条），通过"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
