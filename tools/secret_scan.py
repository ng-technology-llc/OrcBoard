#!/usr/bin/env python3
"""密钥扫描（#2759）：公开仓库之前，把文件、全部引用的历史、对外文字都扫一遍。只管密钥形状，隐私扫描是另一回事。

用法：
  tools/secret_scan.py tree [--dir <目录>]       受版本控制的文件；目录不是仓库时扫全部文件。不给 --dir 时扫本仓库
  tools/secret_scan.py refs --repo-dir <镜像>    全部引用能到的全部提交：每个版本的文件内容、提交对象、附注标签
  tools/secret_scan.py text                      标准输入
三个子命令都认 `--fakes <放行名单>`，默认 tools/secret_fakes.tsv。

规则只有一份，在仓库根的 `redaction.py`：`redact()` 改动了文字就算命中。两样先处理掉，它们不是密钥：
- 邮箱：在每个 `@` 后面垫一个字符，邮箱规则就认不出。不整段删，删了会把 `app:<密码>@host` 里的密码一起带走。
- 已有的 `[已隐去]`：后面紧接着别的字时直接去掉（露出来的尾巴照样查），其余换成 `<>`（去成空的，
  `密码名=` 会把下一行当成值）。

输出：每处命中一行 `secret <文件>:<行>`，不打印命中的串。挨得近、分不清边界的几处并成一段，写
`secret <文件>:<起行>-<止行>`，范围盖住并进去的每一处，整段原文的 sha256 才放行。refs 的文件前面带提交号；提交对象和附注标签写
`<提交号>:<行>`、`<引用名>:<行>`，行按 `git cat-file -p` 的输出数；文件名本身命中时行是 0。历史里同一个文件的同一段
只在最早出现的版本报。
退出码：0 干净，1 有命中，2 读不全（同时有命中也是 2，命中照样列出）；读不全的原因写在 stderr。

图片只扫 PNG 的文字块，扫两遍取并集：原样一遍，键和值之间的 NUL 换成等号再一遍。

放行名单每行三列，制表符分开：文件、命中那一段（redact 换掉的原文）的 sha256、为什么是假的。只放编出来的串；
平台前缀加足够长度的假串不进名单，在源文件里改成拼接写法。

refs 扫的是每个版本的整个文件，不是补丁里的加号行：新增行一定在新版本里，跨行的私钥也不会因为只改了几行而漏。
不联网，不读凭据文件；只用标准库。
"""

import argparse
import hashlib
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import redaction  # noqa: E402

FAKES = ROOT / "tools" / "secret_fakes.tsv"
MARK = redaction.MARK
MARKS = re.compile("(?:" + re.escape(MARK) + ")+")
MAX_TRIES = 500  # 一段命中最多试这么多个边界（4096 位的私钥有五十多行）
GUARD = "\ue000"  # 垫在 @ 后面的私用区字符，哪条规则都不认它
OLD_MARK = re.compile(re.escape(MARK[:-1]) + r"\]?(?P<tail>(?=[^\s\"'`,;(){}\[\]<>\\\x80-\U0010ffff]))?")
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
PNG_PIXELS = {b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"gAMA", b"cHRM", b"sRGB", b"pHYs", b"bKGD", b"sBIT", b"tIME"}


class Unreadable(Exception):
    """读不全：不能当作通过。"""


# ── 一段文字里的命中 ──

def prepare(text):
    """去掉邮箱和已有的标记（做法见文件头）。"""
    return OLD_MARK.sub(lambda m: "" if m.group("tail") is not None else "<>", text.replace("@", "@" + GUARD))


def redacted(text):
    """挨着的标记并成一个：中间没有原文，分不出各到哪。"""
    return MARKS.sub(lambda m: MARK, redaction.redact(text))


def segments(text):
    """`redact()` 换掉的每一段：[(行号，并成一段的是「起行-止行」, 原文的 sha256)]。"""
    before = prepare(text)
    after = redaction.redact(before)
    if after == before:
        return []
    found = []
    for start, end, merged in spans(before, after):
        first = before.count("\n", 0, start) + 1
        last = before.count("\n", 0, max(end - 1, 0)) + 1
        original = before[start:end].replace(GUARD, "")
        found.append((f"{first}-{last}" if merged else str(first),
                      hashlib.sha256(original.encode("utf-8", "surrogatepass")).hexdigest()))
    return found


def spans(before, after):
    """每一段在 before 里的起止，和它是不是几处并成的。before 里没有标记，after 里标记之间的文字原样留着，按顺序对回去。

    一段命中里面也可能有后面那截文字（私钥块里的换行、带引号口令里的空格），所以先算每段最晚能到哪；
    能到的地方不止一处时，拿 redact() 试：只把这一段换成标记、只留这一段不换，两种结果都还是 after，才是它的边界。
    试不出来就和下一段并成一段：只会多报，不会漏。"""
    runs = [len(m.group()) // len(MARK) for m in MARKS.finditer(after)]
    after = MARKS.sub(lambda m: MARK, after)
    first, *kept = after.split(MARK)
    if not runs or not before.startswith(first) or not before.endswith(kept[-1]):
        return [(0, len(before), True)]  # 规则除了换标记还改了别的，对不回去：整份算一段
    marks = [len(first)]  # 每个标记在 after 里的位置
    for literal in kept[:-1]:
        marks.append(marks[-1] + len(MARK) + len(literal))
    latest = [len(before) - len(kept[-1])]
    for literal in reversed(kept[:-1]):
        latest.append(before.rfind(literal, 0, max(latest[-1] - 1, 0)))
    latest.reverse()

    found = []
    start, opened, low = len(first), 0, len(first) + 1  # 这一段从哪起、从第几个标记起、最早到哪
    for i, literal in enumerate(kept):
        if latest[i] < low:
            return [*found, (start, len(before), True)]  # 同上，剩下的算一段
        ends = [latest[i]]
        if i < len(kept) - 1:
            ends = [before.find(literal, low)]
            while ends[-1] < latest[i] and len(ends) < MAX_TRIES:
                ends.append(before.find(literal, ends[-1] + 1))
        low = ends[0] + len(literal) + 1
        if len(ends) > 1:
            head, tail = after[:marks[opened]], after[marks[i] + len(MARK):]
            ends = (end for end in ends if redacted(after[:marks[i]] + MARK + before[end:]) == after
                    and redacted(head + before[start:end] + tail) == after)
        end = next(iter(ends), None)
        if end is None:
            continue
        found.append((start, end, i > opened or runs[i] > 1))
        start, opened = end + len(literal), i + 1
        low = start + 1
    return found


def hits_in(data):
    """一份内容里的命中。"""
    return list(dict.fromkeys(hit for text in decode(data) for hit in segments(text)))


def decode(data):
    """文件内容 → 要扫的几份文字，命中取并集。图片只取带文字的数据块；别的解不开就是读不全。"""
    if data.startswith(PNG_MAGIC):
        return png_text(data)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise Unreadable("不是 UTF-8") from None
    if "\0" in text:  # 不带 BOM 的 UTF-16 也能当 UTF-8 解开，字母之间全是 NUL，什么规则都认不出
        raise Unreadable("有 NUL 字符")
    return [text]


def png_text(data):
    texts = []
    pos = len(PNG_MAGIC)
    kind = b""
    while kind != b"IEND":
        size = int.from_bytes(data[pos:pos + 4], "big")
        kind = data[pos + 4:pos + 8]
        body = data[pos + 8:pos + 8 + size]
        pos += size + 12
        if pos > len(data):
            raise Unreadable("PNG 不完整")
        if kind == b"zTXt" or (kind == b"iTXt" and body.partition(b"\0")[2][:1] == b"\1"):
            raise Unreadable("PNG 里有压缩的文字")
        if kind not in PNG_PIXELS:
            texts.append(body.decode("latin-1"))
    if pos != len(data):
        raise Unreadable("PNG 后面还有别的内容")
    raw = "\n".join(texts)
    # 键和值用 NUL 隔开。换成等号才认得出「password 键、口令值」，可也会让 `Comment=DB_PASSWORD=…` 认不出，所以原样的照扫。
    return [raw, re.sub("\0+", "=", raw)]


# ── 结果 ──

def printable(name):
    """文件名也可能带着密钥；换行会把一行输出拆成两行。"""
    return redaction.redact(prepare(name)).replace(GUARD, "").replace("\n", "\\n").replace("\r", "\\r")


class Report:
    def __init__(self, fakes):
        self.fakes = fakes
        self.lines = {}  # 当有序集合用：同一行两处命中只写一次
        self.problems = {}

    def add(self, name, hits, where=""):
        for line, digest in hits:
            if (name, digest) not in self.fakes:
                self.lines[f"secret {where}{printable(name)}:{line}"] = None

    def scan(self, name, read, where=""):
        """`read()` 给出内容；返回命中（读不全时没有）。"""
        try:
            hits = hits_in(read())
        except (Unreadable, OSError) as e:
            self.problem(where + printable(name), e)
            return []
        self.add(name, hits, where)
        return hits

    def scan_name(self, name, where=""):
        self.add(name, [(0, digest) for _, digest in segments(name)], where)

    def problem(self, what, why):
        why = why.strerror if isinstance(why, OSError) else str(why)
        self.problems[f"读不全 {what}：{why}"] = None

    def finish(self):
        for line in self.lines:
            print(line)
        for line in self.problems:
            print(line, file=sys.stderr)
        return 2 if self.problems else 1 if self.lines else 0


def load_fakes(path):
    rows = set()
    try:
        text = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise Unreadable("放行名单读不了") from None
    for n, raw in enumerate(text.splitlines(), 1):
        if not raw.strip() or raw.startswith("#"):
            continue
        cols = raw.split("\t")
        if len(cols) != 3 or not all(c.strip() for c in cols) or not re.fullmatch(r"[0-9a-f]{64}", cols[1]):
            raise Unreadable(f"放行名单第 {n} 行不是「文件、sha256、为什么是假的」三列")
        rows.add((cols[0], cols[1]))
    return rows


# ── git ──

class Git:
    """只读本地对象：不带调用者的 GIT_*（提交前钩子里会指到别的仓库），不看全局配置，不许走任何协议去补缺的对象，
    不认 replace 和 graft（它们会把原来的提交藏起来）。仓库直接指定，不往上层目录找。"""

    def __init__(self, directory):
        dotgit = Path(directory) / ".git"
        self.cwd = directory
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(GIT_DIR=os.path.abspath(dotgit if os.path.lexists(dotgit) else directory),
                        GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL="none",
                        GIT_NO_LAZY_FETCH="1", GIT_NO_REPLACE_OBJECTS="1", GIT_GRAFT_FILE=os.devnull,
                        GIT_OPTIONAL_LOCKS="0", GIT_TERMINAL_PROMPT="0", LC_ALL="C")

    def popen(self, *args, **kwargs):
        return subprocess.Popen(["git", "-c", "core.fsmonitor=false", "-c", "advice.graftFileDeprecated=false", *args], cwd=self.cwd, env=self.env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, **kwargs)

    def run(self, *args, stdin=b""):
        try:
            proc = self.popen(*args, stderr=subprocess.PIPE)
        except OSError as e:
            raise Unreadable(f"git 跑不起来（{e.strerror}）") from None
        out, err = proc.communicate(stdin)
        if proc.returncode or err.strip():  # 坏引用只给一句警告、退出码仍是 0
            first = (err.decode("utf-8", "replace").strip().splitlines() or [f"退出码 {proc.returncode}"])[0]
            raise Unreadable(f"git {args[0]}：{printable(first)}")
        return out


class Objects:
    """一个常驻的 `git cat-file --batch`，按对象号取内容。"""

    def __init__(self, git):
        self.proc = git.popen("cat-file", "--batch", stderr=subprocess.DEVNULL)

    def get(self, oid, kind):
        try:
            self.proc.stdin.write(oid.encode() + b"\n")
            self.proc.stdin.flush()
        except BrokenPipeError:
            raise Unreadable("git cat-file 中途退出") from None
        head = self.proc.stdout.readline().split()
        if len(head) != 3:
            raise Unreadable(f"缺对象 {oid}")
        data = self.proc.stdout.read(int(head[2]))
        if len(data) != int(head[2]) or self.proc.stdout.read(1) != b"\n" or head[1].decode() != kind:
            raise Unreadable(f"对象 {oid} 读不出来")
        return data

    def close(self):
        self.proc.stdin.close()
        self.proc.stdout.close()
        self.proc.wait()


# ── 三个子命令 ──

def tracked_files(directory):
    names = {}
    for row in Git(directory).run("ls-files", "-s", "-z").split(b"\0"):
        if row and not row.startswith(b"160000 "):  # 子模块只是一个提交号
            names[os.fsdecode(row.split(b"\t", 1)[1])] = None
    return list(names)


def all_files(directory, report):
    names = []

    def failed(e):
        report.problem(printable(os.path.relpath(e.filename, directory)), e)

    for base, dirs, files in os.walk(directory, onerror=failed):
        links = [d for d in dirs if os.path.islink(os.path.join(base, d))]
        names += [os.path.relpath(os.path.join(base, f), directory) for f in files + links]
    return sorted(names)


def read_path(path):
    mode = os.lstat(path).st_mode
    if stat.S_ISLNK(mode):
        return os.fsencode(os.readlink(path))
    if not stat.S_ISREG(mode):  # 命名管道一打开就卡住
        raise Unreadable("不是普通文件")
    return path.read_bytes()


def scan_tree(directory, report):
    directory = Path(directory)
    names = tracked_files(directory) if os.path.lexists(directory / ".git") else all_files(directory, report)
    if not names and not report.problems:
        raise Unreadable("一个文件都没有")
    for name in names:
        report.scan_name(name)
        report.scan(name, lambda name=name: read_path(directory / name))


def scan_refs(directory, report):
    git = Git(directory)
    if git.run("rev-parse", "--is-shallow-repository").strip() != b"false":
        raise Unreadable("是浅克隆，历史不全")
    commits = git.run("rev-list", "--all", "--reverse").decode().split()
    if not commits:
        raise Unreadable("一个提交都没有")
    objects = Objects(git)
    try:
        scan_tags(git, objects, report)
        for oid in commits:
            report.scan(oid, lambda oid=oid: objects.get(oid, "commit"))
        scan_blobs(git, objects, commits, report)
    finally:
        objects.close()


def scan_tags(git, objects, report):
    """附注标签的说明也跟着引用公开。标签可以套标签；最后指到的不是提交，历史里就走不到它，算读不全。"""
    for row in git.run("for-each-ref", "--format=%(objecttype) %(objectname) %(refname)").decode("utf-8", "surrogateescape").splitlines():
        kind, oid, ref = row.split(" ", 2)
        report.scan_name(ref)
        while kind == "tag":
            data = objects.get(oid, "tag")
            report.scan(ref, lambda data=data: data)
            oid, kind = (line.split(b" ", 1)[1].decode() for line in data.split(b"\n", 2)[:2])
        if kind != "commit":
            report.problem(printable(ref), "指到的不是提交")


def scan_blobs(git, objects, commits, report):
    """每个提交相对每个父提交换上的文件版本（合并提交也算，根提交算全部文件），同一个文件的同一版只扫一次。"""
    out = git.run("diff-tree", "--stdin", "-r", "-m", "--root", "--raw", "-z", "--no-abbrev", "--no-renames",
                  stdin="".join(c + "\n" for c in commits).encode())
    fields = iter(out.split(b"\0"))
    where = ""
    versions = {}  # 对象号 → {文件: 最早的提交}
    for field in fields:
        if not field.startswith(b":"):
            where = field.strip()[:12].decode() + ":"
            continue
        _, mode, _, oid, _ = field.split(b" ")
        name = os.fsdecode(next(fields))
        if mode not in (b"000000", b"160000"):  # 删掉的、子模块
            versions.setdefault(oid.decode(), {}).setdefault(name, where)
    reported = set()
    named = set()
    for oid, names in versions.items():
        try:
            hits = hits_in(objects.get(oid, "blob"))
        except Unreadable as e:
            for name, where in names.items():
                report.problem(where + printable(name), e)
            hits = []
        for name, where in names.items():
            if name not in named:
                named.add(name)
                report.scan_name(name, where)
            report.add(name, [h for h in hits if (name, h[1]) not in reported], where)
            reported.update((name, digest) for _, digest in hits)


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = argparse.ArgumentParser(description="扫密钥形状：0 干净，1 有命中，2 读不全")
    commands = parser.add_subparsers(dest="command", required=True)
    tree = commands.add_parser("tree", help="受版本控制的文件；目录不是仓库时扫全部文件")
    tree.add_argument("--dir", default=str(ROOT))
    refs = commands.add_parser("refs", help="全部引用、全部提交")
    refs.add_argument("--repo-dir", required=True)
    text = commands.add_parser("text", help="标准输入")
    for sub in (tree, refs, text):
        sub.add_argument("--fakes", default=str(FAKES), help="放行名单，默认 tools/secret_fakes.tsv")
    args = parser.parse_args(argv)

    report = Report(set())
    try:
        report.fakes = load_fakes(args.fakes)
        if args.command == "tree":
            scan_tree(args.dir, report)
        elif args.command == "refs":
            scan_refs(args.repo_dir, report)
        else:
            report.scan("stdin", sys.stdin.buffer.read)
    except (Unreadable, OSError) as e:
        report.problem(args.command, e)
    return report.finish()


if __name__ == "__main__":
    sys.exit(main())
