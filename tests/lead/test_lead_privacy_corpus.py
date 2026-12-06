"""原话比对的摘录怎么建（issue #8）：`privacy_corpus.py build` 的三处毛病，加上单子点名不许变的现有行为。

被测的是 skills/lead/scripts/privacy_corpus.py 的命令行入口，一律当子进程跑（`python3 -I`）。语料在临时目录里用
程序现造，不从任何真实记录里抄；句子取自 skills/lead/privacy-fiction/base.txt。HOME 指到临时目录，不读本机的
放行表。要打桩的几条（写文件那一步出错、看临时文件的权限、内部错误）由子进程里的 DRIVER 先打桩，再照命令行
原样跑脚本，所以不依赖脚本里的函数叫什么。

issue #20 起摘录只收交办人自己打的字：「只收交办人自己打的字」那一节以下的几组，照那张单的验收逐条写。那几组的
语料一份里有好几份对话，每份对话的记录原样写进去；约定文件用不了的那几条，把脚本和约定文件拷到临时目录里跑，
不动检出里的那两份约定文件。
"""
from __future__ import annotations

import ast
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
from typing import Callable, NamedTuple
import unittest
import zlib

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "skills" / "lead" / "scripts" / "privacy_corpus.py"
FICTION = REPO_ROOT / "skills" / "lead" / "privacy-fiction" / "base.txt"

# 只防卡死：结论不看跑得快慢。
TIMEOUT = 300

NOT_WORD = re.compile(r"[\W_]+")
HAN_PIECE = re.compile(r"[㐀-䶿一-鿿]{4,}")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def plain(text: str) -> str:
    """去掉标点和空白，剩下连着的字。"""
    return NOT_WORD.sub("", text)


# 虚构的句子。LONG 去掉标点后至少 14 个汉字，够得上「连续 10 个以上汉字」；SHORT 是其余的。
ROWS = [line.strip() for line in FICTION.read_text(encoding="utf-8").splitlines() if line.strip()]
LONG = [row for row in ROWS if len(plain(row)) >= 14]
SHORT = [row for row in ROWS if row not in LONG]
if len(LONG) < 10 or len(SHORT) < 12:
    raise RuntimeError("skills/lead/privacy-fiction/base.txt 里的句子不够这组测试用")

EVERYDAY = [LONG[0], LONG[1]]  # 每份对话里都有的两句平常话
SAID, SAID_TOO = LONG[2], LONG[3]  # 这条测试要看的、交办人说的话
PASTED, PASTED_TOO = LONG[4], LONG[5]  # 粘贴进来的内容
NOT_SAID, NOT_SAID_TOO, NOT_SAID_EITHER = LONG[6], LONG[7], LONG[8]  # 程序写的：提示、工具结果、压缩摘要
REPLY = LONG[9]  # 助手回的话
WORDS = "amber birch cedar delta ember fjord grove harbor inlet".split()  # 凑数的英文词，不成句

WHO = "交办" + "人"  # 拼出来写：整词后面连着引号写在这个文件里，隐私扫描会当成原话
LONE = "\ud83d"  # 孤立的代理字符：半个表情符号
LONE_IN_JSON = "\\ud83d"  # 它在对话记录里的写法：单个转义

OPEN_TAG = '<pasted_content id="4f9a12c7">'
CLOSE_TAG = '</pasted_content id="4f9a12c7">'
OTHER_OPEN_TAG = '<pasted_content id="b03e77d1">'

# 评审（PR #16 首轮）复现用的长内容。长消息的现有规矩：一条消息超过 3000 字，只留头尾各 500 字。
LONG_PASTE = "\n".join([PASTED, PASTED_TOO] * 130)  # 约 6000 字的粘贴内容，自己就超过上限
SPEECH = [row for row in ROWS if row not in (*EVERYDAY, REPLY) and row not in LONG_PASTE]  # 一大段话，一行一句
SPEECH_TEXT = "\n".join(SPEECH)  # 比头尾各留的 500 字长，又不到上限：单独成一条消息时本来一字不少
if len(LONG_PASTE) < 5000 or not 800 < len(SPEECH_TEXT) <= 3000:
    raise RuntimeError("skills/lead/privacy-fiction/base.txt 里的句子凑不出评审复现要的长度")

STRUCTURED_NAMES = ("requests.json", "requests-archive.jsonl", "questions.json", "questions-archive.jsonl",
                    "decisions.md", "HANDOFF-archive.md")
SUMMARY_WORD = "压缩摘要"
COUNT_AFTER = re.compile(SUMMARY_WORD + r"[^\d，,；;。]*?(\d+)")
COUNT_BEFORE = re.compile(r"(\d+)\s*条[^\d，,；;。]*?" + SUMMARY_WORD)

# 子进程里的桩。write：打开来写的文件，头一次写只写进去一半就抛异常；rename：改名那一步抛异常；
# watch：改名之前记下临时文件在哪、权限是多少，再照常改名；loads：读 JSON 时抛异常。
# 抛的都是 RuntimeError（不是 OSError），异常信息里带着一句消息内容。桩起了作用就往记号文件里记一行。
DRIVER = r'''"""先打桩，再照命令行原样跑脚本。用法：driver.py <桩> <记号文件> <异常里带的话> <脚本> [参数…]"""
import builtins
import io
import json
import os
import runpy
import stat
import sys

stub, marker, carried, script = sys.argv[1:5]
sys.argv = [script, *sys.argv[5:]]
real_open, real_write, real_replace, real_rename = builtins.open, os.write, os.replace, os.rename


def note(text):
    with real_open(marker, "a", encoding="utf-8") as out:
        out.write(text + "\n")


def fail(step):
    note("fired " + step)
    raise RuntimeError(carried)


class HalfWritten:
    def __init__(self, real):
        self._real = real

    def write(self, data):
        self._real.write(data[:max(1, len(data) // 2)])
        self._real.flush()
        fail("write")

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    def __enter__(self):
        return self

    def __exit__(self, *problem):
        self._real.close()
        return False

    def __getattr__(self, name):
        return getattr(self._real, name)


def open_half_written(file, mode="r", *args, **kwargs):
    real = real_open(file, mode, *args, **kwargs)
    return HalfWritten(real) if set(mode) & set("wax+") else real


def write_half(fd, data):
    real_write(fd, data[:max(1, len(data) // 2)])
    fail("os.write")


def refuse_rename(source, target, *args, **kwargs):
    fail("rename")


def watched(real):
    def rename(source, target, *args, **kwargs):
        note(json.dumps({"temp": os.path.abspath(os.fspath(source)), "to": os.path.abspath(os.fspath(target)),
                         "mode": stat.S_IMODE(os.stat(source).st_mode)}))
        return real(source, target, *args, **kwargs)
    return rename


def refuse_loads(*args, **kwargs):
    fail("loads")


if stub == "write":
    builtins.open = io.open = open_half_written  # os.fdopen、Path.open、Path.write_text 走的都是 io.open
    os.write = write_half
elif stub == "rename":
    os.replace = os.rename = refuse_rename
elif stub == "watch":
    os.umask(0)  # 600 得是程序自己定的，不是碰巧被 umask 收紧的
    os.replace, os.rename = watched(real_replace), watched(real_rename)
elif stub == "loads":
    json.loads = refuse_loads
else:
    raise SystemExit("unknown stub")
runpy.run_path(script, run_name="__main__")
'''


class World:
    """整个模块共用的临时目录；每条测试在里面另起自己的目录。"""

    tmp: Path
    home: Path  # 空的，里面没有放行表
    gitconfig: Path  # 空的全局 git 配置
    driver: Path
    serial = 0


class Run(NamedTuple):
    code: int
    out: str
    err: str


def setUpModule() -> None:
    World.tmp = Path(tempfile.mkdtemp(prefix="lead-privacy-corpus-")).resolve()
    if any((parent / ".git").exists() for parent in (World.tmp, *World.tmp.parents)):
        shutil.rmtree(World.tmp, ignore_errors=True)
        raise RuntimeError("临时目录在某个 git 检出里，摘录写不进去：换一个 TMPDIR 再跑")
    World.home = World.tmp / "home"
    World.home.mkdir()
    World.gitconfig = World.tmp / "gitconfig"
    World.gitconfig.write_text("", encoding="utf-8")
    World.driver = World.tmp / "driver.py"
    World.driver.write_text(DRIVER, encoding="utf-8")


def tearDownModule() -> None:
    shutil.rmtree(World.tmp, ignore_errors=True)


def child_env() -> dict[str, str]:
    """子进程的环境从头搭：不带调用者的 GIT_*、HERDR_*，HOME 不是本机的。"""
    return {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(World.home),
        "GIT_CONFIG_GLOBAL": str(World.gitconfig),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CEILING_DIRECTORIES": str(World.tmp),
    }


def run_script(*args: str, stub: tuple[str, ...] = ()) -> Run:
    """跑一次命令行。给了 stub（桩、记号文件、异常里带的话）就经 DRIVER 跑。"""
    through = ["-B", str(World.driver), *stub] if stub else []
    res = subprocess.run([sys.executable, "-I", *through, str(SCRIPT), *args], env=child_env(), cwd=World.tmp,
                         capture_output=True, timeout=TIMEOUT)
    return Run(res.returncode, res.stdout.decode("utf-8", "backslashreplace"),
               res.stderr.decode("utf-8", "backslashreplace"))


def git(*args: str) -> None:
    res = subprocess.run(["git", *args], env=child_env(), cwd=World.tmp, capture_output=True, text=True,
                         encoding="utf-8", errors="replace", timeout=TIMEOUT)
    if res.returncode != 0:
        raise RuntimeError(f"夹具里的 git {args[0]} 没跑成：{res.stderr.strip()}")


# ---------- 现造的语料 ----------


def record(content: object, **extra: object) -> str:
    """一条「用户」记录：一行 JSON，照对话记录的紧凑写法。content 是字符串或文字块列表。"""
    World.serial += 1
    row = {
        "parentUuid": None,
        "isSidechain": False,
        "userType": "external",
        "sessionId": "5b0c1d2e-0000-4000-8000-000000000008",
        "type": "user",
        "message": {"role": "user", "content": content},
        "uuid": f"00000000-0000-4000-8000-{World.serial:012d}",
        "timestamp": "2026-03-02T09:15:00.000Z",
    }
    row.update(extra)
    return json.dumps(row, ensure_ascii=False, separators=(",", ":"))


def reply(text: str) -> str:
    """一条助手的回话。"""
    World.serial += 1
    row = {
        "isSidechain": False,
        "sessionId": "5b0c1d2e-0000-4000-8000-000000000008",
        "type": "assistant",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
        "uuid": f"00000000-0000-4000-8000-{World.serial:012d}",
        "timestamp": "2026-03-02T09:16:00.000Z",
    }
    return json.dumps(row, ensure_ascii=False, separators=(",", ":"))


def blocks(*texts: str) -> list[dict[str, str]]:
    return [{"type": "text", "text": text} for text in texts]


def summary(quoted: str, **extra: object) -> str:
    """一条会话压缩后自动生成的摘要：也是「用户」这一类记录，里面转述了一句话。"""
    text = f"Summary of the earlier conversation, generated automatically.\n\n1. Primary request: {quoted}\n"
    return record(text, isCompactSummary=True, isVisibleInTranscriptOnly=True, **extra)


def json_lines(rows: list[dict[str, object]]) -> str:
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)


def structured_files() -> dict[str, str]:
    """六个结构化文件，每个两条。"""
    return {
        "requests.json": json.dumps({"requests": [{"id": "r3", "said": SHORT[0]}, {"id": "r4", "said": SHORT[1]}]},
                                    ensure_ascii=False, indent=2),
        "requests-archive.jsonl": json_lines([{"id": "r1", "said": SHORT[2]}, {"id": "r2", "said": SHORT[3]}]),
        "questions.json": json.dumps({"questions": [{"id": "q3", "answer": SHORT[4], "reply": None},
                                                    {"id": "q4", "answer": None, "reply": SHORT[5]}]},
                                     ensure_ascii=False, indent=2),
        "questions-archive.jsonl": json_lines([{"id": "q1", "answer": SHORT[6]}, {"id": "q2", "reply": SHORT[7]}]),
        "decisions.md": f"# 决定\n\n- 2026-03-02 {WHO}确认「{SHORT[8]}」\n- 2026-03-03 {WHO}说「{SHORT[9]}」\n",
        "HANDOFF-archive.md": f"# 交接\n\n- {WHO}原话「{SHORT[10]}」\n- {WHO}问「{SHORT[11]}」\n",
    }


def new_corpus(root: Path, *lines: str) -> Path:
    """一份语料：六个结构化文件，加一份对话（两句平常话、一句回话，中间是这条测试要看的记录）。"""
    root.mkdir(parents=True)
    for name, text in structured_files().items():
        (root / name).write_text(text, encoding="utf-8")
    conversation = root / "projects" / "-srv-inventory" / "5b0c1d2e-0000-4000-8000-000000000008.jsonl"
    conversation.parent.mkdir(parents=True)
    conversation.write_text("".join(f"{line}\n" for line in (record(EVERYDAY[0]), reply(REPLY), *lines,
                                                              record(EVERYDAY[1]))), encoding="utf-8")
    return root


def read_extract(path: Path) -> list[dict[str, str]]:
    """摘录的每一行。孤立的代理字符不管照哪种不丢字的办法写出去，这里都读得回来。"""
    return [json.loads(line) for line in path.read_bytes().decode("utf-8", "surrogatepass").split("\n") if line.strip()]


def snapshot(root: Path) -> dict[str, tuple[bytes, int, int]]:
    """目录里每一项的内容、权限、修改时间。"""
    return {path.relative_to(root).as_posix(): (path.read_bytes() if path.is_file() else b"",
                                                 stat.S_IMODE(path.lstat().st_mode), path.lstat().st_mtime_ns)
            for path in sorted(root.rglob("*"))}


def summary_counts(out: str) -> list[int | None]:
    """统计里讲压缩摘要的每一行各写了几条；读不出数的行给 None。不看这一行别的措辞，也不看它排在第几行。"""
    counts: list[int | None] = []
    for line in out.splitlines():
        if SUMMARY_WORD in line:
            match = COUNT_AFTER.search(line) or COUNT_BEFORE.search(line)
            counts.append(int(match[1]) if match else None)
    return counts


class CorpusCase(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="case-", dir=World.tmp))
        self.private = self.dir / "private"  # 摘录所在的目录：里面只该有摘录
        self.private.mkdir()
        self.extract = self.private / "extract.jsonl"
        self.marker = self.dir / "marker.txt"
        self.corpora = 0

    def corpus(self, *lines: str) -> Path:
        self.corpora += 1
        return new_corpus(self.dir / f"corpus-{self.corpora}", *lines)

    def build(self, *sources: Path, stub: str = "", carried: str = SAID, out: Path | None = None) -> Run:
        through = (stub, str(self.marker), carried) if stub else ()
        return run_script("build", "--from", *map(str, sources), "--out", str(out or self.extract), stub=through)

    def check(self, repo: Path) -> Run:
        return run_script("check", "--against", str(self.extract), "--repo-dir", str(repo))

    def repo(self, files: dict[str, list[str]]) -> Path:
        """一个现建的检出，文件都已加进暂存区（比对读的是受版本控制的文件）。"""
        repo = self.dir / "repo"
        git("init", "-q", str(repo))
        for relative, lines in files.items():
            path = repo / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
        git("-C", str(repo), "add", "-A")
        return repo

    def messages(self) -> list[str]:
        return [row["text"] for row in read_extract(self.extract) if row["kind"] == "message"]

    def hidden(self) -> list[str]:
        return sorted(path.name for path in self.private.iterdir() if path.name.startswith("."))

    def fired(self) -> list[str]:
        return self.marker.read_text(encoding="utf-8").splitlines() if self.marker.exists() else []

    def assert_no_content(self, run: Run, *more: str) -> None:
        """输出里没有任何消息内容：每句话里连续 4 个以上汉字的每一段都不在。"""
        shown = run.out + run.err
        for text in (*ROWS, *more):
            for piece in HAN_PIECE.findall(text) or [text]:
                self.assertNotIn(piece, shown, "输出里带了消息内容")

    def built(self, *lines: str) -> list[str]:
        """造一份带这几条记录的语料，建摘录，给出摘录里的每条消息。平常话照收，助手的回话不收。"""
        run = self.build(self.corpus(*lines))
        self.assertEqual(run.code, 0, f"build 没成：{run.err}")
        self.assert_no_content(run)
        self.assertEqual(self.hidden(), [], "摘录所在的目录里留下了临时文件")
        messages = self.messages()
        for sentence in EVERYDAY:
            self.assertIn(sentence, messages, "平常说的话没收进摘录")
        self.assertNotIn(REPLY, "\n".join(messages), "助手的回话进了摘录")
        return messages

    def beyond_everyday(self, *lines: str) -> str:
        """这几条记录在摘录里留下的文字（那两句平常话不算）。"""
        return "\n".join(message for message in self.built(*lines) if message not in EVERYDAY)

    def assert_left_out(self, *lines: str) -> None:
        self.assertEqual(sorted(self.built(*lines)), sorted(EVERYDAY), "不该收的记录进了摘录")


class UnclosedPasteTest(CorpusCase):
    """毛病 1：文字块以没闭合的粘贴开头标签起头时，只去掉这一个标签，后面的全收。"""

    def test_content_after_the_unclosed_tag_is_collected_without_the_tag(self) -> None:
        """验收 1：一个文字块，没闭合的粘贴开头标签，后面是粘贴内容。"""
        text = self.beyond_everyday(record(blocks(f"{OPEN_TAG}\n{PASTED}")))
        self.assertIn(PASTED, text, "没闭合的粘贴开头标签后面的内容没收进摘录")
        self.assertNotIn("pasted_content", text, "标签本身进了摘录")

    def test_same_when_the_message_content_is_a_plain_string(self) -> None:
        """验收 1 的另一种记录写法：content 是字符串，不是文字块列表。"""
        text = self.beyond_everyday(record(f"{OPEN_TAG}\n{PASTED}"))
        self.assertIn(PASTED, text, "没闭合的粘贴开头标签后面的内容没收进摘录")
        self.assertNotIn("pasted_content", text, "标签本身进了摘录")

    def test_same_for_an_opening_tag_without_attributes(self) -> None:
        """验收 1 的另一种标签写法：开头标签不带 id。"""
        text = self.beyond_everyday(record(blocks(f"<pasted_content>\n{PASTED}")))
        self.assertIn(PASTED, text, "没闭合的粘贴开头标签后面的内容没收进摘录")
        self.assertNotIn("pasted_content", text, "标签本身进了摘录")

    def test_unclosed_paste_block_then_a_sentence_in_the_next_block(self) -> None:
        """验收 2：两个文字块，第一块是没闭合的粘贴块，第二块是一句话。"""
        text = self.beyond_everyday(record(blocks(f"{OPEN_TAG}\n{PASTED}", SAID)))
        self.assertIn(SAID, text, "第二块的话没收进摘录")
        self.assertIn(PASTED, text, "第一块（没闭合的粘贴块）的内容没收进摘录")
        self.assertNotIn("pasted_content", text, "标签本身进了摘录")

    def test_sentence_after_a_blank_line_in_the_same_block(self) -> None:
        """验收 3：一个文字块，没闭合的粘贴开头标签、粘贴内容、空行、一句话。"""
        text = self.beyond_everyday(record(blocks(f"{OPEN_TAG}\n{PASTED}\n\n{SAID}")))
        self.assertIn(SAID, text, "和没闭合的粘贴内容同在一块的那句话没收进摘录")
        self.assertIn(PASTED, text, "标签后面的内容要全收")
        self.assertNotIn("pasted_content", text, "标签本身进了摘录")

    def test_sentence_before_the_unclosed_paste_keeps_everything(self) -> None:
        """验收 4（现有行为）：一句话在前，没闭合的粘贴块在后，整块照旧全收。"""
        whole = f"{SAID}\n{OPEN_TAG}\n{PASTED}"
        text = self.beyond_everyday(record(blocks(whole)))
        self.assertIn(SAID, text)
        self.assertIn(PASTED, text)
        self.assertEqual(text, whole, "没闭合的粘贴标签在一块中间时，这一块要一字不动地收")

    def test_block_with_nothing_but_the_unclosed_tag_is_not_collected(self) -> None:
        """验收 5：一个文字块只有一个没闭合的粘贴开头标签，后面什么都没有。"""
        cases = (
            ("只有标签", record(blocks(OPEN_TAG)), []),
            ("标签后面只有空白", record(blocks(f"{OPEN_TAG}\n  \n")), []),
            ("content 是字符串", record(OPEN_TAG), []),
            ("下一块有话", record(blocks(OPEN_TAG, SAID)), [SAID]),
        )
        for name, line, expected in cases:
            with self.subTest(name):
                self.assertEqual(sorted(self.built(line)), sorted([*EVERYDAY, *expected]),
                                 "只有标签的文字块不该在摘录里留下任何东西")

    def test_block_starting_with_another_tag_is_dropped_whole(self) -> None:
        """验收 6（现有行为）：以别的标签开头的文字块整块不收，闭合没闭合都一样。"""
        cases = (
            ("闭合的提示", f"<system-reminder>\n{NOT_SAID}\n</system-reminder>"),
            ("没闭合的提示", f"<system-reminder>\n{NOT_SAID}"),
            ("带属性的别的标签", f'<task-notification id="7c1e">\n{NOT_SAID}\n\n{NOT_SAID_TOO}'),
        )
        for name, text in cases:
            with self.subTest(name):
                self.assert_left_out(record(blocks(text)))
        with self.subTest("下一块的话照收"):
            messages = self.built(record(blocks(f"<system-reminder>\n{NOT_SAID}\n</system-reminder>", SAID)))
            self.assertEqual(sorted(messages), sorted([*EVERYDAY, SAID]))

    def test_closed_paste_block_is_removed_and_the_sentence_after_it_kept(self) -> None:
        """验收 7（现有行为）：闭合的粘贴块后面跟着一句话。"""
        text = self.beyond_everyday(record(blocks(f"{OPEN_TAG}\n{PASTED}\n{CLOSE_TAG}\n{SAID}")))
        self.assertIn(SAID, text, "闭合的粘贴块后面的话没收进摘录")
        self.assertNotIn(PASTED, text, "闭合的粘贴块里的内容进了摘录")
        self.assertEqual(text, SAID)

    def test_unclosed_paste_right_after_a_closed_one(self) -> None:
        """做法 1：先去掉闭合的粘贴块，剩下的以没闭合的开头标签起头，也只去掉这个标签。"""
        text = self.beyond_everyday(record(blocks(
            f"{OPEN_TAG}\n{PASTED}\n{CLOSE_TAG}\n{OTHER_OPEN_TAG}\n{PASTED_TOO}\n\n{SAID}")))
        self.assertIn(SAID, text, "没闭合的粘贴内容后面的话没收进摘录")
        self.assertIn(PASTED_TOO, text, "没闭合的粘贴开头标签后面的内容没收进摘录")
        self.assertNotIn(PASTED, text, "闭合的粘贴块里的内容进了摘录")
        self.assertNotIn("pasted_content", text, "标签本身进了摘录")

    def test_pasted_markup_right_after_the_tag_does_not_drop_the_block(self) -> None:
        """做法 1：去掉开头标签以后，这一块不再按「以标签开头就整块排除」判断——粘贴进来的可能就是带标签的文字。"""
        text = self.beyond_everyday(record(blocks(
            f'{OPEN_TAG}\n<section class="notice">{PASTED}</section>\n\n{SAID}')))
        self.assertIn(PASTED, text, "粘贴内容以标签开头时，整块被当成程序写的丢掉了")
        self.assertIn(SAID, text, "粘贴内容以标签开头时，同一块里的话没收进摘录")

    def test_only_the_leading_unclosed_tag_is_removed(self) -> None:
        """做法 1：只去掉起头的那一个标签，后面的一字不少，不许删到块尾。"""
        rest = f"{PASTED}\n{OTHER_OPEN_TAG}\n{PASTED_TOO}"
        text = self.beyond_everyday(record(blocks(f"{OPEN_TAG}\n{rest}")))
        self.assertIn(rest, text, "起头的标签后面的内容没有全收")
        self.assertNotIn(OPEN_TAG, text, "起头的标签本身进了摘录")

    def assert_speech_whole(self, text: str) -> None:
        """那一大段话一字不少：每一句都在，而且原样连着。"""
        missing = [sentence for sentence in SPEECH if sentence not in text]
        self.assertEqual(len(missing), 0, f"那一大段话 {len(SPEECH)} 句里有 {len(missing)} 句没收进摘录")
        self.assertIn(SPEECH_TEXT, text, "那一大段话没有原样收进摘录")

    def test_long_unclosed_paste_does_not_squeeze_out_the_words_in_another_block(self) -> None:
        """评审复现 A：没闭合的长粘贴一块，一大段话另起一块，合起来超过长消息的上限；那段话一字不少。"""
        unclosed = f"{OPEN_TAG}\n{LONG_PASTE}"
        for name, texts in (("粘贴块在前", (unclosed, SPEECH_TEXT)), ("粘贴块在后", (SPEECH_TEXT, unclosed))):
            with self.subTest(name):
                self.assert_speech_whole(self.beyond_everyday(record(blocks(*texts))))

    def test_dispatch_mark_inside_unclosed_paste_does_not_drop_the_words_in_another_block(self) -> None:
        """评审复现 B：没闭合的粘贴内容开头带派工标记，一句话另起一块；这句话照收。"""
        unclosed = f"{OPEN_TAG}\nRead and follow /srv/briefs/review.md exactly. Parameters: ISSUE=12.\n{PASTED}"
        for name, texts in (("粘贴块在前", (unclosed, SAID)), ("粘贴块在后", (SAID, unclosed))):
            with self.subTest(name):
                self.assertIn(SAID, self.beyond_everyday(record(blocks(*texts))),
                              "粘贴内容里带派工标记，把另一块里的话也丢了")

    def test_long_unclosed_paste_does_not_cut_the_words_after_it_in_the_same_block(self) -> None:
        """评审「不挡合并」那条：同一块里，没闭合的长粘贴、空行、一大段话；这段话一字不少。"""
        text = self.beyond_everyday(record(blocks(f"{OPEN_TAG}\n{LONG_PASTE}\n\n{SPEECH_TEXT}")))
        self.assert_speech_whole(text)


class CompactSummaryTest(CorpusCase):
    """毛病 2：会话压缩后自动生成的摘要不是交办人说的话。"""

    def test_compact_summary_is_not_collected(self) -> None:
        """验收 8 前半：带 isCompactSummary: true 的记录不进摘录；写成 false 的照常收。"""
        messages = self.built(record(SAID), summary(NOT_SAID), record(SAID_TOO, isCompactSummary=False))
        self.assertNotIn(NOT_SAID, "\n".join(messages), "压缩摘要里转述的话进了摘录")
        self.assertEqual(sorted(messages), sorted([*EVERYDAY, SAID, SAID_TOO]))

    def test_statistics_count_the_one_summary(self) -> None:
        """验收 8 后半：统计里有一行讲排除了几条压缩摘要，这里是 1 条。"""
        run = self.build(self.corpus(record(SAID), summary(NOT_SAID), record(SAID_TOO, isCompactSummary=False)))
        self.assertEqual(run.code, 0, f"build 没成：{run.err}")
        self.assert_no_content(run)
        counts = summary_counts(run.out)
        self.assertTrue(counts, "build 的统计里没有讲压缩摘要的一行")
        self.assertEqual(set(counts), {1}, "统计里压缩摘要的条数不是 1")

    def test_count_includes_summaries_another_rule_would_drop_anyway(self) -> None:
        """做法 4：数的是带 isCompactSummary: true 的记录条数，别的规则本来也会挡掉的照样算；多份语料加在一起。"""
        first = self.corpus(summary(NOT_SAID), summary(NOT_SAID_TOO, isMeta=True))
        second = self.corpus(summary(NOT_SAID_EITHER, isSidechain=True))
        run = self.build(first, second)
        self.assertEqual(run.code, 0, f"build 没成：{run.err}")
        self.assert_no_content(run)
        self.assertEqual(sorted(self.messages()), sorted([*EVERYDAY, *EVERYDAY]), "压缩摘要进了摘录")
        counts = summary_counts(run.out)
        self.assertTrue(counts, "build 的统计里没有讲压缩摘要的一行")
        self.assertNotIn(None, counts, "讲压缩摘要的那一行里读不出条数")
        self.assertIn(3, counts, "两份语料一共 3 条压缩摘要，统计里没有这个数")


class LoneSurrogateTest(CorpusCase):
    """毛病 3 前半：孤立的代理字符不能让整次建立失败。"""

    def test_sentence_with_a_lone_surrogate_is_kept_and_still_matches(self) -> None:
        """验收 9：话中间带一个孤立的代理字符，build 退出 0、摘录里有这句话，check 对不带它的同一句话能命中。"""
        han = plain(SAID)[:14]
        head, tail = han[:6], han[6:]  # 哪一半都不到 10 个字：要命中，读回来的得还是原来那一句
        run = self.build(self.corpus(record(f"{head}@LONE@{tail}").replace("@LONE@", LONE_IN_JSON)))
        self.assertEqual(run.code, 0, f"对话里有孤立的代理字符，build 就失败了：{run.err}")
        self.assert_no_content(run, han)
        self.assertEqual(self.hidden(), [], "摘录所在的目录里留下了临时文件")
        self.assertTrue(f"{head}{LONE}{tail}" in self.messages(), "摘录里读回来的不是原来那句话（丢了字或者变了样）")

        repo = self.repo({"notes/stocktake.md": ["# stocktake notes", f"- {head}{tail}", "- see you on Wednesday"]})
        checked = self.check(repo)
        self.assert_no_content(checked, han)
        self.assertEqual([line for line in checked.out.splitlines() if line.startswith("corpus ")],
                         ["corpus notes/stocktake.md:2"], f"check 没有命中那句话：{checked.err}")
        self.assertEqual(checked.code, 1)


class WriteFailureTest(CorpusCase):
    """毛病 3 后半：写摘录时不管出什么错，临时文件都删掉，以不带内容的提示退出 2。"""

    def assert_clean_failure(self, stub: str) -> None:
        run = self.build(self.corpus(record(SAID)), stub=stub, carried=SAID)
        self.assertTrue(self.fired(), "桩没有拦到写文件的那一步：脚本换了写法，这条测试的桩要跟着认")
        self.assertEqual(run.code, 2, f"写文件那一步出错，要退出 2：{run.err}")
        self.assertEqual(self.hidden(), [], "写摘录出错以后，临时文件还留在摘录所在的目录里")
        self.assertFalse(self.extract.exists(), "没写成的摘录不该出现")
        self.assert_no_content(run)
        self.assertNotIn("Traceback", run.err)
        self.assertIn("摘录文件", run.err, "要以「摘录文件写不了」这类提示退出")
        self.assertNotIn("内部错误", run.err, "要以「摘录文件写不了」这类提示退出，不是「内部错误」")
        self.assertTrue(run.err.startswith("privacy_corpus: "), "报错要带脚本自己的前缀")

    def test_error_other_than_oserror_while_writing_leaves_no_temporary_file(self) -> None:
        """验收 10：写到一半抛一个不是 OSError 的异常（临时文件里已经有半行原话）。"""
        self.assert_clean_failure("write")

    def test_error_other_than_oserror_at_the_rename_leaves_no_temporary_file(self) -> None:
        """验收 10：临时文件写完了，改名那一步抛一个不是 OSError 的异常。"""
        self.assert_clean_failure("rename")


class PrivateFilesTest(CorpusCase):
    """不变式：摘录和临时文件只写在检出之外，权限 600；语料只读；格式不变。"""

    def test_extract_and_its_temporary_file_are_600(self) -> None:
        """验收 11（现有行为）：摘录文件和临时文件的权限都是 600，umask 放开也一样。"""
        run = self.build(self.corpus(record(SAID)), stub="watch")
        self.assertEqual(run.code, 0, f"build 没成：{run.err}")
        seen = [json.loads(line) for line in self.fired()]
        self.assertTrue(seen, "没看到「先写临时文件、再改名成摘录」的那一步")
        for step in seen:
            temp = Path(step["temp"])
            self.assertEqual(temp.parent, self.private.resolve(), "临时文件要和摘录在同一个目录")
            self.assertTrue(temp.name.startswith("."), "临时文件的名字要以 . 开头")
            self.assertEqual(step["mode"], 0o600, "临时文件的权限不是 600")
            self.assertEqual(Path(step["to"]), self.extract.resolve())
        self.assertEqual(stat.S_IMODE(self.extract.stat().st_mode), 0o600, "摘录文件的权限不是 600")
        self.assertEqual(self.hidden(), [], "摘录所在的目录里留下了临时文件")

    def test_corpus_is_left_untouched_and_extract_rows_keep_three_fields(self) -> None:
        """语料只读；摘录每行一个 JSON，只有 kind、at、text 三项。"""
        source = self.corpus(record(SAID), summary(NOT_SAID))
        before = snapshot(source)
        run = self.build(source)
        self.assertEqual(run.code, 0, f"build 没成：{run.err}")
        self.assertEqual(snapshot(source), before, "build 动了语料目录")
        rows = read_extract(self.extract)
        self.assertEqual({row["kind"] for row in rows}, {"message", *STRUCTURED_NAMES})
        for row in rows:
            self.assertEqual(sorted(row), ["at", "kind", "text"])
            self.assertTrue(all(isinstance(value, str) for value in row.values()))
            self.assertTrue(row["text"].strip())
            if row["kind"] == "message":
                self.assertRegex(row["at"], DATE)
            else:
                self.assertEqual(row["at"], "")

    def test_extract_is_refused_inside_a_checkout_or_the_corpus(self) -> None:
        """摘录只写在检出之外，也不写进语料目录：拒绝，退出 2，什么都不写。"""
        source = self.corpus(record(SAID))
        repo = self.repo({"README.md": ["# demo", "nothing here"]})
        for name, out in (("检出里", repo / "extract.jsonl"), ("语料目录里", source / "extract.jsonl")):
            with self.subTest(name):
                before = snapshot(out.parent)
                run = self.build(source, out=out)
                self.assertEqual(run.code, 2, run.err)
                self.assertTrue(run.err.startswith("privacy_corpus: "))
                self.assert_no_content(run)
                self.assertEqual(snapshot(out.parent), before, "拒绝以后还是写了东西")


class ExistingRulesTest(CorpusCase):
    """验收 12：现有的排除规则不变，各一条。"""

    def test_tool_result_record_is_left_out(self) -> None:
        """工具结果：记录里有 tool_result 块，整条不收，紧凑和带空格的两种写法都一样。"""
        compact = record([{"type": "tool_result", "tool_use_id": "toolu_01", "content": NOT_SAID},
                          {"type": "text", "text": SAID}])
        spaced = json.dumps(json.loads(compact), ensure_ascii=False)
        self.assertIn('"type":"tool_result"', compact)
        self.assertIn('"type": "tool_result"', spaced)
        for name, line in (("紧凑写法", compact), ("带空格的写法", spaced)):
            with self.subTest(name):
                self.assert_left_out(line)

    def test_sidechain_record_is_left_out(self) -> None:
        """旁支对话。"""
        self.assert_left_out(record(SAID, isSidechain=True))

    def test_meta_record_is_left_out(self) -> None:
        """标了 isMeta 的。"""
        self.assert_left_out(record(SAID, isMeta=True))

    def test_prompt_not_typed_by_a_person_is_left_out(self) -> None:
        """不是人打的：promptSource 不是 typed 或 queued 的不收，是的照收。"""
        for source in ("scheduled", "remote"):
            with self.subTest(source):
                self.assert_left_out(record(SAID, promptSource=source))
        for source in ("typed", "queued"):
            with self.subTest(source):
                self.assertEqual(sorted(self.built(record(SAID, promptSource=source))), sorted([*EVERYDAY, SAID]))

    def test_origin_other_than_a_person_is_left_out(self) -> None:
        """不是人打的：origin 不是 human 的不收，是的照收。"""
        self.assert_left_out(record(SAID, origin={"kind": "channel"}))
        self.assertEqual(sorted(self.built(record(SAID, origin={"kind": "human"}))), sorted([*EVERYDAY, SAID]))

    def test_message_opening_with_the_dispatch_mark_is_left_out(self) -> None:
        """开头带派工标记的。"""
        self.assert_left_out(record(f"Read and follow /srv/briefs/implement.md exactly. Parameters: ISSUE=12.\n{SAID}"))

    def test_half_written_last_line_is_skipped(self) -> None:
        """会话中断时最后一行只写了一半：跳过这一行，别的照收。"""
        source = self.corpus(record(SAID))
        conversation = next((source / "projects").rglob("*.jsonl"))
        cut = record(SAID_TOO)
        with open(conversation, "a", encoding="utf-8") as out:
            out.write(cut[:len(cut) - 30])
        run = self.build(source)
        self.assertEqual(run.code, 0, f"build 没成：{run.err}")
        self.assertEqual(sorted(self.messages()), sorted([*EVERYDAY, SAID]))


class UnchangedTest(CorpusCase):
    """不变式：输出不带内容、命中的算法不动、旧摘录照样读得了、只用标准库。"""

    def test_internal_error_prints_no_content(self) -> None:
        """脚本自己的兜底报错（同一规则的另一处）：读语料时出了意料之外的错，退出 2，只有一行不带内容的提示。"""
        run = self.build(self.corpus(record(SAID)), stub="loads", carried=SAID)
        self.assertTrue(self.fired(), "桩没有拦到读 JSON 的那一步")
        self.assertEqual(run.code, 2, run.err)
        self.assert_no_content(run)
        self.assertEqual(run.out, "")
        self.assertEqual(len(run.err.splitlines()), 1, "兜底报错只该有一行")
        self.assertTrue(run.err.startswith("privacy_corpus: "), "报错要带脚本自己的前缀")
        self.assertEqual(sorted(path.name for path in self.private.iterdir()), [])

    def test_old_extract_is_still_read_and_hit_thresholds_stay(self) -> None:
        """旧格式的摘录照样读得了；连续 10 个汉字或 8 个英文词相同才算命中，差一个都不算。"""
        self.extract.write_text(
            json.dumps({"kind": "message", "at": "2026-03-02", "text": SAID}, ensure_ascii=False) + "\n"
            + json.dumps({"kind": "message", "at": "2026-03-03", "text": " ".join(WORDS)}, ensure_ascii=False) + "\n"
            + json.dumps({"kind": "decisions.md", "at": "", "text": SHORT[8]}, ensure_ascii=False) + "\n",
            encoding="utf-8")
        self.extract.chmod(0o600)
        han = plain(SAID)
        repo = self.repo({"docs/handover.md": [
            f"keep {han[:10]} here",
            f"keep {han[:9]} here",
            " ".join(WORDS[:8]),
            " ".join(WORDS[:7]),
        ]})
        checked = self.check(repo)
        self.assert_no_content(checked, han, " ".join(WORDS[:7]))
        self.assertEqual([line for line in checked.out.splitlines() if line.startswith("corpus ")],
                         ["corpus docs/handover.md:1", "corpus docs/handover.md:3"], checked.err)
        self.assertEqual(checked.code, 1)

    def test_only_standard_library(self) -> None:
        """只用标准库：除了同目录的 privacy_scan，不引别的。"""
        names = set()
        for node in ast.walk(ast.parse(SCRIPT.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0:
                names.add((node.module or "").split(".")[0])
        self.assertEqual(sorted(names - set(sys.stdlib_module_names) - {"privacy_scan"}), [])


# ---------- 只收交办人自己打的字（issue #20） ----------

SCRIPTS_DIR = SCRIPT.parent
CONTRACT_DIR = SCRIPTS_DIR.parent / "contract"  # 领队工具自带的那份约定：装到别处时带的是它
SCHEMA_IN_CONTRACT = Path("docs", "contract", "schemas", "board-message.schema.json")
EXAMPLES = CONTRACT_DIR / "docs" / "contract" / "examples" / "board-message.json"
NEEDED = ("auto", "lead_skill_message", "recommendation_request", "reserved_prefix", "answer_numbered",
          "answer_quoted")  # 做法 3、4、6 要用的几种

HEAD = 400  # 脚本里的 DISPATCH_HEAD：一条消息只看开头这么多个字符
MARK = "Read and follow"  # 脚本里的 DISPATCH_MARK：派工固定模板开头那句英文
BRIEFS = "/srv/tools/skills/lead/briefs"  # 领队任务书所在的目录（虚构的安装位置）
TEMPLATE = (f"{MARK} {BRIEFS}/implement.md exactly. Parameters: ISSUE=12 BRANCH=issue-12 "
            "WORKTREE=/srv/worktrees/inventory-12 TARGET=dev.")
ASK_AGAIN = "请按 grilling 格式重问这道题，给推荐答案和理由。"  # 约定里「请补推荐」固定的后半句
RELAYED = "Another Claude session sent a message:"  # 别的会话转来的话固定的外壳
RELAYED_NOTE = f'{RELAYED}\n<session-note from="tea-ledger">\n{NOT_SAID}\n</session-note>'
SEVEN = ("程序", "领队", "通知", "来自", "转告", "转达", "lead")  # 方括号标题里有其中之一才算通知
# 输出里不许出现的：这几种消息固定的开头。句子本身由 assert_no_content 照 ROWS 查。
OPENINGS = (MARK, "skills/lead/briefs", "TAKEOVER", "HANDOVER", "RESUME", RELAYED, "grilling", "看守程序",
            "看板自动消息", "库房自动消息")

FOLLOW = [LONG[10], LONG[11]]  # 跟进的两句平常话
MORE = LONG[12:]  # 其余够长的句子，哪条测试要用就按下标取
PREAMBLE = "，".join(SHORT * 2)  # 一长串平常话，没有换行：垫在一条消息前面，把后面的字推到要的位置上
if len(MORE) < 15 or len(PREAMBLE) < HEAD + 50 or len(plain("".join(MORE))) < 80:
    raise RuntimeError("skills/lead/privacy-fiction/base.txt 里的句子不够 issue #20 这几组测试用")


class Tally(NamedTuple):
    """build 打的数：合计那一行的有效消息，和它后面三行里的 <a> 到 <h>。"""

    kept: int  # 合计行的有效消息
    whole: int  # <a> 整份不收的对话
    inside: int  # <b> 这些对话里本来会收的消息
    dropped: int  # <c> 不收的几处，是 <d> 到 <g> 的和
    brief: int  # <d> 任务书路径（数消息）
    contract: int  # <e> 按约定（数文字块）
    bracket: int  # <f> 方括号标题（数文字块）
    relayed: int  # <g> 别的会话转来（数文字块）
    answers: int  # <h> 只收回答的回执（数文字块）


def tally_of(kept: int, *, whole: int = 0, inside: int = 0, brief: int = 0, contract: int = 0, bracket: int = 0,
             relayed: int = 0, answers: int = 0) -> Tally:
    """造的数据该打出来的数；没写的都是 0。"""
    return Tally(kept, whole, inside, brief + contract + bracket + relayed, brief, contract, bracket, relayed, answers)


KEPT_COUNT = re.compile(r"有效消息 (\d+) 条")
# 单子上的三行，一字不差，占位的地方只有数字。
TALLY_LINES = (
    ("整份不收的对话 <a> 份，里面本来会收的消息 <b> 条",
     re.compile(r"整份不收的对话 (\d+) 份，里面本来会收的消息 (\d+) 条")),
    ("不收的 <c> 处：任务书路径 <d>，按约定 <e>，方括号标题 <f>，别的会话转来 <g>",
     re.compile(r"不收的 (\d+) 处：任务书路径 (\d+)，按约定 (\d+)，方括号标题 (\d+)，别的会话转来 (\d+)")),
    ("只收回答的回执 <h> 条", re.compile(r"只收回答的回执 (\d+) 条")),
)


def contract_defs() -> dict[str, dict]:
    """约定文件里的各种写法（检出里领队工具自带的那一份）。只拿来核对夹具的形状。"""
    return json.loads((CONTRACT_DIR / SCHEMA_IN_CONTRACT).read_text(encoding="utf-8"))["$defs"]


def not_typed(body: str) -> dict[str, tuple[str, str]]:
    """约定里不是交办人打的六种，各一条：名字 -> (约定里它的写法, 一条这样的消息)。body 是消息里带的那句话。"""
    defs = contract_defs()
    lead = {entry["title"]: entry["pattern"] for entry in defs["lead_skill_message"]["anyOf"]}
    return {
        "自动消息": (defs["auto"]["pattern"], f"【看板自动消息】{body}"),
        "接班": (lead["接班"], f"TAKEOVER lead-tool-shelf {body}"),
        "恢复": (lead["恢复"], f"RESUME：{body}"),
        "别的领队的话": (lead["别的领队的话"], f"来自 tea-ledger 领队：{body}"),
        "通知": (lead["通知"], f"来自 tool-shelf 的通知（{body}）"),
        "请补推荐": (defs["recommendation_request"]["pattern"], f"回答 Q13「{body}」：{ASK_AGAIN}"),
    }


def everyday() -> list[str]:
    """一份平常的对话：两句平常话，中间一句助手的回话。"""
    return [record(EVERYDAY[0]), reply(REPLY), record(EVERYDAY[1])]


def talk(*contents: object) -> list[str]:
    """一份对话：每项内容（字符串或文字块列表）一条用户记录，后面各跟一句助手的回话。"""
    return [line for content in contents for line in (record(content), reply(REPLY))]


def corpus_of(root: Path, *conversations: list[str]) -> Path:
    """一份语料：六个结构化文件，加给定的几份对话；每份对话的记录原样写进去，不另加别的。"""
    root.mkdir(parents=True)
    for name, text in structured_files().items():
        (root / name).write_text(text, encoding="utf-8")
    folder = root / "projects" / "-srv-inventory"
    folder.mkdir(parents=True)
    for number, lines in enumerate(conversations, 1):
        (folder / f"5b0c1d2e-0000-4000-8000-{number:012d}.jsonl").write_text(
            "".join(f"{line}\n" for line in lines), encoding="utf-8")
    return root


def run_copy(script: Path, *args: str) -> Run:
    """跑一次拷到别处的脚本，环境和 run_script 一样。"""
    res = subprocess.run([sys.executable, "-I", str(script), *args], env=child_env(), cwd=World.tmp,
                         capture_output=True, timeout=TIMEOUT)
    return Run(res.returncode, res.stdout.decode("utf-8", "backslashreplace"),
               res.stderr.decode("utf-8", "backslashreplace"))


class OwnWordsCase(CorpusCase):
    """issue #20 的几组共用：一份语料里好几份对话，另带一份平常的对话；看摘录，也看 build 打的数。"""

    def source(self, *conversations: list[str]) -> Path:
        self.corpora += 1
        return corpus_of(self.dir / f"corpus-{self.corpora}", everyday(), *conversations)

    def tally(self, run: Run) -> Tally:
        """从 build 的输出里读出那几个数。三行要一字不差、只有数字、挨在一起，打在合计那一行后面。"""
        lines = run.out.splitlines()
        totals = [at for at, line in enumerate(lines) if line.startswith("合计 ")]
        self.assertEqual(len(totals), 1, "build 的统计里要有合计那一行，而且只有一行")
        kept = KEPT_COUNT.search(lines[totals[0]])
        self.assertIsNotNone(kept, "合计那一行里读不出有效消息的条数")
        numbers, places = [int(kept[1])], []
        for shape, pattern in TALLY_LINES:
            found = [(at, match) for at, line in enumerate(lines) if (match := pattern.fullmatch(line))]
            self.assertEqual(len(found), 1, f"build 的统计里要有这样一行（只有数字，正好一行）：{shape}")
            places.append(found[0][0])
            numbers += [int(value) for value in found[0][1].groups()]
        self.assertGreater(places[0], totals[0], "这三行要打在合计那一行后面")
        self.assertEqual(places, list(range(places[0], places[0] + 3)), "这三行要挨在一起，照单子上的顺序")
        return Tally(*numbers)

    def expect(self, conversations: list[list[str]], kept: list[str], **counts: int) -> Run:
        """这几份对话建摘录：除了那两句平常话，收下的消息正好是 kept；打的数对得上 counts（没写的都是 0）。"""
        run = self.build(self.source(*conversations))
        self.assertEqual(run.code, 0, f"build 没成：{run.err}")
        self.assert_no_content(run, *OPENINGS)
        self.assertEqual(self.hidden(), [], "摘录所在的目录里留下了临时文件")
        with self.subTest(看="摘录"):
            self.assertEqual(sorted(self.messages()), sorted([*EVERYDAY, *kept]), "摘录里收下的消息不对")
        with self.subTest(看="统计"):
            self.assertEqual(self.tally(run), tally_of(len(EVERYDAY) + len(kept), **counts),
                             "build 打的数和造的数据对不上")
        return run


class DispatchedConversationTest(OwnWordsCase):
    """做法 1、2：第一条消息是派工固定模板的对话整份不收；只在开头提到领队任务书路径的，只丢那一条。"""

    def test_conversation_opened_by_the_template_is_left_out_whole(self) -> None:
        """验收 1：第一条消息以固定模板开头，后面两条跟进不带；三条都不收，仓库里含跟进那句话的文件不命中。
        对照：同样两条跟进放在第一条是平常话的对话里，照收，命中。"""
        repo = self.repo({"notes/follow-up.md": ["# follow-up notes", f"- {FOLLOW[0]}", f"- {FOLLOW[1]}",
                                                 "- see you on Wednesday"]})
        both = ["corpus notes/follow-up.md:2", "corpus notes/follow-up.md:3"]
        cases = (
            ("第一条是固定模板", TEMPLATE, [], {"whole": 1, "inside": 2}, [], 0),
            ("第一条是固定模板，写成文字块", blocks(TEMPLATE), [], {"whole": 1, "inside": 2}, [], 0),
            ("对照：第一条是平常话", SAID, [SAID, *FOLLOW], {}, both, 1),
        )
        for name, first, kept, counts, hits, code in cases:
            with self.subTest(name):
                self.expect([talk(first, *FOLLOW)], kept, **counts)
                checked = self.check(repo)
                self.assert_no_content(checked)
                with self.subTest(看="比对"):
                    self.assertEqual([line for line in checked.out.splitlines() if line.startswith("corpus ")], hits,
                                     f"仓库里含跟进那句话的文件，命中的行不对：{checked.err}")
                    self.assertEqual(checked.code, code)

    def test_template_past_the_opening_characters_does_not_mark_the_conversation(self) -> None:
        """验收 2：模板那句英文出现在第一条消息开头 DISPATCH_HEAD 个字符之后，不算派给干活窗口的对话，照现在的
        规矩收。整句英文落在这之内（不在最开头）的算。"""
        cases = (
            ("整句英文正好落在开头的字符之内", HEAD - len(MARK), True),
            ("英文跨在界上，最后一个字母出了界", HEAD - len(MARK) + 1, False),
            ("英文从界外开始", HEAD, False),
        )
        for name, start, dispatched in cases:
            with self.subTest(name):
                first = f"{PREAMBLE[:start]}{TEMPLATE}"
                self.assertEqual(first.index(MARK), start, "夹具：那句英文没落在要的位置上")
                if dispatched:
                    self.expect([talk(first, *FOLLOW)], [], whole=1, inside=2)
                else:
                    self.expect([talk(first, *FOLLOW)], [first, *FOLLOW])

    def test_records_that_do_not_count_do_not_hide_the_template(self) -> None:
        """验收 3：对话开头先有不算数的记录（isMeta、isSidechain、压缩摘要、工具结果各一条），然后才是模板开头的
        消息，仍算派给干活窗口的对话。"""
        tool = record([{"type": "tool_result", "tool_use_id": "toolu_01", "content": NOT_SAID_TOO},
                       {"type": "text", "text": PASTED}])
        skipped = {"isMeta": record(NOT_SAID, isMeta=True), "isSidechain": record(NOT_SAID_EITHER, isSidechain=True),
                   "压缩摘要": summary(PASTED_TOO), "工具结果": tool}
        spaced = json.dumps(json.loads(tool), ensure_ascii=False)  # 同一条工具结果，JSON 里带空格的写法
        self.assertIn('"type": "tool_result"', spaced)
        cases = (*((f"前面只有{name}", [line]) for name, line in skipped.items()),
                 ("前面只有工具结果，带空格的写法", [spaced]),
                 ("前面四种各一条", list(skipped.values())))
        for name, before in cases:
            with self.subTest(name):
                self.expect([[*before, reply(REPLY), *talk(TEMPLATE, *FOLLOW)]], [], whole=1, inside=2)

    def test_message_naming_a_lead_brief_is_left_out_alone(self) -> None:
        """验收 4 之一、做法 2：一条消息开头提到领队任务书的路径，只有这一条不收，后面的平常话照收，不许整份不收。"""
        mention = f"把 `skills/lead/briefs/plan-review.md` 第三节改一下，{SAID}"
        cases = (
            ("第一句提到一份任务书", [mention, *FOLLOW], FOLLOW),
            ("后面的消息提到任务书", [FOLLOW[0], mention, FOLLOW[1]], FOLLOW),
            ("不用模板的派工提示：你是", [f"你是这张单的评审，按 {BRIEFS}/review.md 做，ISSUE=12。{NOT_SAID}", *FOLLOW],
             FOLLOW),
            ("不用模板的派工提示：Follow", [f"Follow {BRIEFS}/fixer.md. ISSUE=12 BRANCH=issue-12\n{NOT_SAID}", *FOLLOW],
             FOLLOW),
            ("不用模板的派工提示：ISSUE=", [f"ISSUE=12 BRANCH=issue-12，任务书是 {BRIEFS}/merge_main2.md\n{NOT_SAID}",
                                  *FOLLOW], FOLLOW),
        )
        for name, contents, kept in cases:
            with self.subTest(name):
                self.expect([talk(*contents)], kept, brief=1)
        with self.subTest("对照：路径在开头的字符之外"):
            late = f"{PREAMBLE[:HEAD]}{BRIEFS}/review.md"
            self.expect([talk(late, *FOLLOW)], [late, *FOLLOW])

    def test_brief_named_under_another_directory_is_kept(self) -> None:
        """验收 4 之二：第一句提到别的目录下的 briefs/<名字>.md（前面没有 skills/lead/），三条都照收。"""
        cases = (
            ("别的目录下的 briefs", f"把 docs/briefs/review.md 第三节改一下，{SAID}"),
            ("只提到那个目录，后面没有文件名", f"skills/lead/briefs/ 这个目录先别动，{SAID}"),
        )
        for name, first in cases:
            with self.subTest(name):
                self.expect([talk(first, *FOLLOW)], [first, *FOLLOW])

    def test_template_inside_a_closed_paste_does_not_mark_the_conversation(self) -> None:
        """验收 4 之三：第一条是一句平常话加一个闭合的粘贴块，粘贴块里有模板那句英文和任务书路径；三条都照收，
        粘贴块里的字不收。"""
        paste = f"{OPEN_TAG}\n{TEMPLATE}\n{PASTED}\n{CLOSE_TAG}"
        for name, first in (("平常话在前", f"{SAID}\n{paste}"), ("粘贴块在前", f"{paste}\n{SAID}")):
            with self.subTest(name):
                self.expect([talk(first, *FOLLOW)], [SAID, *FOLLOW])

    def test_first_message_that_is_only_a_closed_paste_does_not_mark_the_conversation(self) -> None:
        """验收 5：第一条整段是一个闭合的粘贴块（里面是固定模板），不算派给干活窗口的对话，后面的消息照收。"""
        self.expect([talk(f"{OPEN_TAG}\n{TEMPLATE}\n{PASTED}\n{CLOSE_TAG}", *FOLLOW)], [*FOLLOW])


class NotTypedByTheOwnerTest(OwnWordsCase):
    """做法 3、4、5、7：按约定认得出的、方括号标题开头的通知、别的会话转来的，都不是交办人打的字，按文字块不收。"""

    def test_messages_in_the_contract_forms_are_left_out(self) -> None:
        """验收 6：约定里的六种（自动消息、接班、恢复、别的领队的话、通知、请补推荐）各一条，不收；把这些开头的字
        放在一句话中间的，照收。"""
        for name, (shape, text) in not_typed(NOT_SAID).items():
            with self.subTest(name):
                self.assertRegex(text, shape, "夹具：这一条不是约定里的写法")
                self.expect([talk(SAID, text, SAID_TOO)], [SAID, SAID_TOO], contract=1)
            with self.subTest(f"对照：{name}的开头在一句话中间"):
                middle = f"{SAID_TOO}，{text}"
                self.expect([talk(SAID, middle)], [SAID, middle])

    def test_examples_that_ship_with_the_contract(self) -> None:
        """验收 7：约定文件自带的例子（examples/board-message.json 的 valid，从 1 数）逐条喂进去，照单子上那张表。"""
        keep, drop = object(), object()
        table = {1: keep, 2: keep, 3: keep, 4: drop, 5: "A（取消）", 6: "是", 7: "A（取消）", 8: drop, 9: drop,
                 10: keep, 11: drop, 12: drop, 13: drop, 14: drop}
        examples = [row["value"] for row in json.loads(EXAMPLES.read_text(encoding="utf-8"))["valid"]]
        self.assertEqual(len(examples), len(table), "约定文件的例子变了：这张表要照单子重新对")
        for number, value in enumerate(examples, 1):
            with self.subTest(例子=number):
                if table[number] is keep:
                    self.expect([talk(SAID, value)], [SAID, value])
                elif table[number] is drop:
                    self.expect([talk(SAID, value)], [SAID], contract=1)
                else:  # 答题卡回执：题目不收，冒号后面的照收
                    self.expect([talk(SAID, value)], [SAID, table[number]], answers=1)

    def test_notice_under_a_bracketed_title_is_left_out(self) -> None:
        """验收 8：方括号标题开头、标题里有那七个词之一的不收，七个词各一条，LEAD 大写的一条。对照都照收：
        reserved_prefix 的三种开头；标题里没有那七个词的；右括号在第 61 位的（在第 60 位的不收）；两个括号之间
        有换行的；左括号出现在句子中间的。"""
        titles = {"程序": "看守程序", "领队": "tea-ledger 领队", "通知": "技能升级通知", "来自": "来自 tool-shelf",
                  "转告": "代为转告", "转达": "代为转达", "lead": "tea-ledger lead", "LEAD": "TEA-LEDGER LEAD"}
        for word, title in titles.items():
            with self.subTest(标题里的词=word):
                self.assertEqual([one for one in SEVEN if one in title.lower()], [word.lower()],
                                 "夹具：标题里要正好有七个词里的这一个")
                self.expect([talk(SAID, f"【{title}】{NOT_SAID}", SAID_TOO)], [SAID, SAID_TOO], bracket=1)

        filler = plain("".join(MORE))  # 只有字：没有标点、换行、括号
        for at, left_out in ((60, True), (61, False)):
            with self.subTest(右括号的位置=at):
                text = f"【{('看守程序' + filler)[:at - 1]}】{SAID}"
                self.assertEqual(text.index("】"), at, "夹具：右括号没落在要的位置上")
                self.expect([talk(text, SAID_TOO)], [SAID_TOO] if left_out else [text, SAID_TOO],
                            bracket=int(left_out))

        reserved = contract_defs()["reserved_prefix"]["pattern"]
        controls = (
            ("旧版看板加在话前面的开头：单聊", f"【看板 · 单聊】{SAID}", True),
            ("旧版看板加在话前面的开头：群发", f"【看板 · 群发】{SAID}", True),
            ("旧版看板加在话前面的开头：查询", f"【看板 · 查询】{SAID}", True),
            ("标题里没有那七个词", f"【紧急】{SAID}", False),
            ("两个括号之间有换行", f"【看守程序\n{NOT_SAID}】{SAID}", False),
            ("左括号在句子中间", f"{SAID}【看守程序】{NOT_SAID}", False),
        )
        for name, text, is_reserved in controls:
            with self.subTest(f"对照：{name}"):
                if is_reserved:
                    self.assertRegex(text, reserved, "夹具：这一条不是约定里 reserved_prefix 的写法")
                self.expect([talk(text, SAID_TOO)], [text, SAID_TOO])

    def test_message_relayed_from_another_session_is_left_out(self) -> None:
        """验收 9：以 Another Claude session sent a message: 开头的不收；这句话出现在句子中间的照收。"""
        with self.subTest("以这句话开头"):
            self.expect([talk(SAID, RELAYED_NOTE, SAID_TOO)], [SAID, SAID_TOO], relayed=1)
        with self.subTest("对照：这句话在句子中间"):
            middle = f"{SAID} {RELAYED} {SAID_TOO}"
            self.expect([talk(middle, FOLLOW[0])], [middle, FOLLOW[0]])

    def test_ordinary_block_beside_a_program_notice_is_kept(self) -> None:
        """验收 10、做法 7：一条记录有两个文字块，第一块是程序通知，第二块是平常话；第二块照收。"""
        cases = (
            ("方括号标题的通知", f"【看守程序】{NOT_SAID}", {"bracket": 1}),
            ("看板自动消息", f"【看板自动消息】{NOT_SAID}", {"contract": 1}),
            ("别的会话转来的话", RELAYED_NOTE, {"relayed": 1}),
        )
        for name, notice, counts in cases:
            with self.subTest(name):
                self.expect([talk(SAID, blocks(notice, SAID_TOO))], [SAID, SAID_TOO], **counts)


class AnswerCardTest(OwnWordsCase):
    """做法 6：答题卡回执里的题目是领队写的，不收；冒号后面的回答照收。"""

    def test_question_is_cut_and_the_written_answer_kept(self) -> None:
        """验收 11：自己写回答的回执，题目里的句子不进摘录，回答里的句子进摘录。有题号和没有题号的各一条；回答
        有两行的一条，两行都进摘录。"""
        defs = contract_defs()
        cases = (
            ("有题号", "answer_numbered", f"回答 Q7「{NOT_SAID}」：{SAID}", SAID),
            ("没有题号", "answer_quoted", f"回答「{NOT_SAID}」：{SAID}", SAID),
            ("回答有两行", "answer_numbered", f"回答 Q7「{NOT_SAID}」：{SAID}\n{SAID_TOO}", f"{SAID}\n{SAID_TOO}"),
        )
        for name, shape, text, answer in cases:
            with self.subTest(name):
                self.assertRegex(text, defs[shape]["pattern"], "夹具：这一条不是约定里回执的写法")
                self.expect([talk(FOLLOW[0], text)], [FOLLOW[0], answer], answers=1)

    def test_written_answer_that_ends_in_a_bracket_is_kept(self) -> None:
        """验收 12：有题号、自己写的回答以全角括号结尾（形状对得上约定里选择题的回答），回答里的句子进摘录。"""
        choice = contract_defs()["file_choice_answer"]
        answer = f"{SHORT[13]}（{SAID}）"
        text = f"回答 Q7「{NOT_SAID}」：{answer}"
        self.assertRegex(text, choice["pattern"], "夹具：这一条的形状要对得上约定里选择题的回答")
        self.assertNotRegex(text, choice["not"]["pattern"])
        self.expect([talk(FOLLOW[0], text)], [FOLLOW[0], answer], answers=1)

    def test_words_whose_first_closing_quote_is_not_followed_by_a_colon_are_kept_whole(self) -> None:
        """验收 13：以「回答」加引号开头、但第一个右引号后面不是冒号的话（下一行又有一段引号加冒号），整条照收，
        两句都进摘录；它不算只收回答的回执。"""
        text = f"回答「{SHORT[3]}」那道题我想了想：{SAID}\n「{SHORT[10]}」：{SAID_TOO}"
        self.assertRegex(text, contract_defs()["answer_quoted"]["pattern"], "夹具：这句话的形状要对得上没有题号的回执")
        self.expect([talk(FOLLOW[0], text)], [FOLLOW[0], text])


class TallyTest(OwnWordsCase):
    """做法 8：build 在合计那一行后面多打三行，只有数字。"""

    def test_numbers_match_the_conversations_that_were_made(self) -> None:
        """验收 14：三行里的数和造的数据逐个对得上，合计行的「有效消息」也对得上；两份语料加在一起。
        不变式：输出不带对话内容，语料只读。每个数都不一样，数错了地方看得出来。"""
        own, lost = MORE[:12], MORE[12:15]  # 收下的句子；整份不收的对话里本来会收的句子
        tool = record([{"type": "tool_result", "tool_use_id": "toolu_02", "content": NOT_SAID_TOO},
                       {"type": "text", "text": PASTED}])
        whole_text = f"回答「{SHORT[3]}」那道题我想了想：{own[9]}\n「{SHORT[10]}」：{own[10]}"
        first = self.source(
            talk(TEMPLATE, *FOLLOW),  # 整份不收：本来会收 2 条
            talk(
                own[0],
                f"你是这张单的评审，按 {BRIEFS}/review.md 做，ISSUE=12。{NOT_SAID}",  # 任务书路径
                f"【看板自动消息】{NOT_SAID}",  # 按约定
                f"TAKEOVER lead-tool-shelf {NOT_SAID_TOO}",  # 按约定
                f"RESUME：{NOT_SAID_EITHER}",  # 按约定
                f"【看守程序】{NOT_SAID}",  # 方括号标题
                f"【值守程序】{NOT_SAID_TOO}",  # 方括号标题
                blocks(f"【tea-ledger 领队通知】{NOT_SAID_EITHER}", own[1]),  # 方括号标题；第二块照收
                f"回答 Q7「{NOT_SAID}」：{own[2]}",  # 只收回答
                f"回答「{NOT_SAID_TOO}」：{own[3]}",  # 只收回答
                f"回答 Q5「{NOT_SAID_EITHER}」：A（{SHORT[13]}）",  # 只收回答（选择题的形状）
                f"【紧急】{own[4]}",  # 照收
                f"【看守程序】请按 {BRIEFS}/plan.md 重新派一次",  # 同时对得上方括号标题：算在前面那条（任务书路径）上
            ),
        )
        second = self.source(
            [record(NOT_SAID, isMeta=True),  # 不算数的记录在前，模板不在最开头：仍是整份不收，本来会收 3 条
             *talk(f"ISSUE=14 这一张：{TEMPLATE}",
                   f"【看守程序】{NOT_SAID}",  # 本来也不收
                   f"回答 Q3「{NOT_SAID_TOO}」：{lost[0]}",  # 本来会收（回答）
                   f"Follow {BRIEFS}/fixer.md. ISSUE=14",  # 本来也不收
                   lost[1],  # 本来会收
                   blocks(f"【看板自动消息】{NOT_SAID}", lost[2])),  # 本来会收（第二块）
             tool],  # 本来也不收
            talk(
                own[5],
                f"来自 tea-ledger 领队：{NOT_SAID}",  # 按约定
                f"来自 tool-shelf 的通知（{NOT_SAID_TOO}）",  # 按约定
                f"回答 Q13「{NOT_SAID_EITHER}」：{ASK_AGAIN}",  # 按约定：请补推荐不算回执
                RELAYED_NOTE,  # 别的会话转来
                blocks(f"【来自 tea-ledger 领队，不需要回我】{NOT_SAID}", f"【看板自动消息】{NOT_SAID_TOO}"),  # 两块各算各的
                f"Follow {BRIEFS}/fixer.md. ISSUE=15 BRANCH=issue-15",  # 任务书路径
                f"回答 Q8「{NOT_SAID}」：{own[6]}\n{own[7]}",  # 只收回答，两行
                f"回答「{NOT_SAID_TOO}」：{SHORT[14]}",  # 只收回答
                f"回答 Q9「{NOT_SAID_EITHER}」：{SHORT[15]}（{own[8]}）",  # 只收回答（括号结尾）
                whole_text,  # 第一个右引号后面不是冒号：整条照收，不算回执
                f"【看板 · 单聊】{own[11]}",  # 照收
                f"{MARK} the checklist on the shelf door. {NOT_SAID}",  # 现行规矩不收（不是第一条）：哪一处都不算
            ),
        )
        kept = [*EVERYDAY, *EVERYDAY, own[0], own[1], own[2], own[3], f"A（{SHORT[13]}）", f"【紧急】{own[4]}", own[5],
                f"{own[6]}\n{own[7]}", SHORT[14], f"{SHORT[15]}（{own[8]}）", whole_text, f"【看板 · 单聊】{own[11]}"]
        expected = tally_of(len(kept), whole=2, inside=5, brief=3, contract=7, bracket=4, relayed=1, answers=6)
        self.assertEqual(len(set(expected)), len(expected), "夹具：每个数都要不一样")
        before = snapshot(first), snapshot(second)

        run = self.build(first, second)
        self.assertEqual(run.code, 0, f"build 没成：{run.err}")
        self.assert_no_content(run, *OPENINGS, "【", "值守程序")
        self.assertEqual(self.hidden(), [], "摘录所在的目录里留下了临时文件")
        self.assertEqual((snapshot(first), snapshot(second)), before, "build 动了语料目录")
        with self.subTest(看="摘录"):
            self.assertEqual(sorted(self.messages()), sorted(kept), "摘录里收下的消息不对")
        with self.subTest(看="统计"):
            self.assertEqual(self.tally(run), expected, "build 打的数和造的数据对不上")


class ContractFileTest(OwnWordsCase):
    """做法 3、9：写法从领队工具自带的那份约定文件里读；约定文件用不了就拒绝，不悄悄退回全都收。"""

    def setUp(self) -> None:
        super().setUp()
        self.copies = 0

    def skill_copy(self, change: Callable[[Path], None] | None = None) -> Path:
        """领队工具装到别处的样子：scripts/ 里的脚本和 contract/ 各拷一份到临时目录（旁边没有检出，也就没有检出
        根下那份约定）。change 拿到拷贝里约定文件的路径，改它或者删它。返回拷贝里的脚本。"""
        self.copies += 1
        skill = self.dir / f"skill-{self.copies}"
        (skill / "scripts").mkdir(parents=True)
        for path in SCRIPTS_DIR.glob("*.py"):
            shutil.copy2(path, skill / "scripts" / path.name)
        shutil.copytree(CONTRACT_DIR, skill / "contract", ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        if change:
            change(skill / "contract" / SCHEMA_IN_CONTRACT)
        return skill / "scripts" / SCRIPT.name

    def build_copy(self, script: Path, source: Path) -> Run:
        return run_copy(script, "build", "--from", str(source), "--out", str(self.extract))

    @staticmethod
    def rewrite(edit: Callable[[dict], object]) -> Callable[[Path], None]:
        """改约定文件里的 JSON：edit 拿到 $defs，就地改。"""
        def change(path: Path) -> None:
            doc = json.loads(path.read_text(encoding="utf-8"))
            edit(doc["$defs"])
            path.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return change

    def test_forms_are_read_from_the_contract_copy_beside_the_scripts(self) -> None:
        """同一规则的其他地方：看板和摘录两边都以约定文件为准，摘录读领队工具自带的那一份，写法不在程序里再抄一份。
        把拷贝里的两种写法换掉，摘录跟着认新的、不再认旧的。"""
        def swap(defs: dict) -> None:
            defs["auto"]["pattern"] = r"^【库房自动消息】\S"
            for entry in defs["lead_skill_message"]["anyOf"]:
                if entry["title"] == "接班":
                    entry["pattern"] = "^HANDOVER "

        old = [f"【看板自动消息】{SAID}", f"TAKEOVER lead-tool-shelf {SAID_TOO}"]
        new = [f"【库房自动消息】{NOT_SAID}", f"HANDOVER lead-tool-shelf {NOT_SAID_TOO}"]
        source = self.source(talk(FOLLOW[0], *old, *new))
        for name, change, kept in (("原样的约定：认旧的两种", None, new), ("换了写法的约定：认新的两种", self.rewrite(swap), old)):
            with self.subTest(name):
                run = self.build_copy(self.skill_copy(change), source)
                self.assertEqual(run.code, 0, f"build 没成：{run.err}")
                self.assert_no_content(run, *OPENINGS)
                with self.subTest(看="摘录"):
                    self.assertEqual(sorted(self.messages()), sorted([*EVERYDAY, FOLLOW[0], *kept]),
                                     "摘录没有照拷贝里那份约定文件的写法认")
                with self.subTest(看="统计"):
                    self.assertEqual(self.tally(run), tally_of(len(EVERYDAY) + 1 + len(kept), contract=2),
                                     "build 打的数和造的数据对不上")

    def test_build_refuses_when_the_contract_file_cannot_be_used(self) -> None:
        """验收 15、做法 9：约定文件缺失、不是合法的 JSON、缺要用的某一种：build 退出 2，输出是固定的那一行，
        不产生摘录文件，目录里不留临时文件。语料里用不用得上这些写法都一样拒绝。"""
        def cut(path: Path) -> None:
            path.write_text(path.read_text(encoding="utf-8")[:200], encoding="utf-8")

        def without(name: str) -> Callable[[Path], None]:
            return self.rewrite(lambda defs: defs.pop(name))

        broken = (("约定文件缺失", Path.unlink), ("不是合法的 JSON", cut),
                  *((f"约定里缺 {name}", without(name)) for name in NEEDED))
        sources = (self.source(talk(SAID, f"【看板自动消息】{NOT_SAID}", f"回答 Q7「{NOT_SAID_TOO}」：{SAID_TOO}")),
                   self.source(talk(SAID, SAID_TOO)))
        with self.subTest("对照：原样的约定文件，拷到别处照样建得出摘录"):
            intact = self.skill_copy()
            for source in sources:
                run = self.build_copy(intact, source)
                self.assertEqual(run.code, 0, f"build 没成：{run.err}")
        self.extract.unlink(missing_ok=True)
        for name, change in broken:
            with self.subTest(name):
                script = self.skill_copy(change)
                reasons = []
                for source in sources:
                    run = self.build_copy(script, source)
                    self.assertEqual(run.code, 2, f"{name}：build 要退出 2，不能悄悄退回全都收")
                    self.assertEqual(run.out, "", "拒绝的时候不打印统计")
                    self.assertEqual(len(run.err.splitlines()), 1, "只打印一行原因")
                    self.assertTrue(run.err.startswith("privacy_corpus: "), "报错要带脚本自己的前缀")
                    self.assertNotIn("内部错误", run.err, "要打印固定的原因，不是兜底的「内部错误」")
                    self.assertNotIn("Traceback", run.err)
                    self.assertIn("约定", run.err, "原因要说明是约定文件的事")
                    self.assert_no_content(run, *OPENINGS)
                    self.assertEqual(sorted(path.name for path in self.private.iterdir()), [],
                                     "不产生摘录文件，目录里也不留临时文件")
                    reasons.append(run.err)
                self.assertEqual(reasons[0], reasons[1], "同一种毛病打印的那一行是固定的，不随语料变")



# ---------- issue #286：UTF-16 和夹带 NUL 的文本照样比 ----------

FILLER = ("Weekly export of the hall bookings", "Seed trays counted twice", "End of export")


def utf16(lines: list[str], codec: str, bom: bytes = b"") -> bytes:
    return bom + "".join(f"{line}\n" for line in lines).encode(codec)


def noise(label: str, size: int) -> bytes:
    """确定的一串「压缩过的数据」：每次一样，里面有 NUL 和不成 UTF-8 的字节。"""
    out = b""
    counter = 0
    while len(out) < size:
        out += hashlib.sha256(f"{label}-{counter}".encode("ascii")).digest()
        counter += 1
    return b"\x00\x9c" + out[:size]


def png_with(text: str) -> bytes:
    """一张真的 PNG（文件头、IHDR、tEXt、IDAT、IEND），tEXt 里带一句话的 UTF-8。"""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 64, 48, 8, 2, 0, 0, 0))
            + chunk(b"tEXt", b"Comment\x00" + text.encode("utf-8")) + chunk(b"IDAT", noise("png", 600))
            + chunk(b"IEND", b""))


class EncodedFileTest(CorpusCase):
    """要做的事「修死角 4」：`privacy_corpus.py check` 和扫描程序用同一套解码，UTF-16LE/BE（带不带 BOM）和夹带少量
    NUL 的文本照样逐行比，行号是解码以后的行；真二进制照旧跳过（保持）。放行表照旧按那一行原样字节的 sha256 认（保持）。

    `--base` 只比新增的行这条路没拿 UTF-16 测：这句话里有的字在 UTF-16 里自带 0x0a 字节，git diff 在字中间切行，
    行号对不上解码后的行；整份比对能稳定定位，验收就落在整份比对上。"""

    def write_extract(self) -> None:
        self.extract.write_text(json.dumps({"kind": "message", "at": "2026-03-02", "text": SAID}, ensure_ascii=False)
                                + "\n", encoding="utf-8")
        self.extract.chmod(0o600)

    def byte_repo(self, files: dict[str, bytes]) -> Path:
        repo = self.dir / "repo"
        git("init", "-q", str(repo))
        for relative, data in files.items():
            path = repo / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        git("-C", str(repo), "add", "-A")
        return repo

    def rows(self, run: Run) -> list[str]:
        return sorted(line for line in run.out.splitlines() if line.startswith("corpus "))

    def test_utf16_and_text_with_nul_are_compared(self) -> None:
        self.write_extract()
        nul_text = ["build id\x00 7f3a91c2\x00", "copied batch 1 of the notes", f"keep {SAID} here", "done"]
        files = {
            "notes/said-utf16le.txt": utf16([FILLER[0], SAID, FILLER[2]], "utf-16-le", b"\xff\xfe"),
            "notes/said-utf16be.txt": utf16([FILLER[0], FILLER[1], SAID], "utf-16-be", b"\xfe\xff"),
            "notes/said-utf16le-plain.txt": utf16([FILLER[1], SAID, FILLER[2]], "utf-16-le"),
            "notes/said-nul.txt": "".join(f"{line}\n" for line in nul_text).encode("utf-8"),
            "notes/photo.png": png_with(SAID),
            "notes/plain.txt": f"{FILLER[0]}\n{FILLER[1]}\n".encode("utf-8"),
        }
        self.assertIn(b"\x00", files["notes/photo.png"][:8000], "夹具不对：PNG 的前 8000 字节里要有 NUL")
        checked = self.check(self.byte_repo(files))
        self.assert_no_content(checked, plain(SAID))
        self.assertEqual(self.rows(checked), [
            "corpus notes/said-nul.txt:3",
            "corpus notes/said-utf16be.txt:3",
            "corpus notes/said-utf16le-plain.txt:2",
            "corpus notes/said-utf16le.txt:2",
        ], "UTF-16 和夹带 NUL 的文本要照样比；真的 PNG 照旧跳过" + checked.err)
        self.assertEqual(checked.code, 1, checked.err)

    def test_allow_list_still_matches_the_raw_line_bytes(self) -> None:
        """保持：放行表按那一行原样字节（UTF-8，不带换行）的 sha256 认；没放行的那一行照报。"""
        self.write_extract()
        allowed, other = f"keep {SAID} here", f"also {SAID} there"
        repo = self.repo({"docs/handover.md": [FILLER[0], allowed, other]})
        allow = World.home / ".local" / "state" / "lead" / "corpus-allow.tsv"
        allow.parent.mkdir(parents=True, exist_ok=True)
        self.addCleanup(allow.unlink, missing_ok=True)
        allow.write_text(f"docs/handover.md\t{hashlib.sha256(allowed.encode('utf-8')).hexdigest()}\t写进交接说明的例句\n",
                         encoding="utf-8")
        allow.chmod(0o600)
        checked = self.check(repo)
        self.assert_no_content(checked, plain(SAID))
        self.assertEqual(self.rows(checked), ["corpus docs/handover.md:3"], checked.err)
        self.assertEqual(checked.code, 1, checked.err)


if __name__ == "__main__":
    unittest.main()
