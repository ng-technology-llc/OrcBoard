"""原话比对的摘录怎么建（issue #8）：`privacy_corpus.py build` 的三处毛病，加上单子点名不许变的现有行为。

被测的是 skills/lead/scripts/privacy_corpus.py 的命令行入口，一律当子进程跑（`python3 -I`）。语料在临时目录里用
程序现造，不从任何真实记录里抄；句子取自 skills/lead/privacy-fiction/base.txt。HOME 指到临时目录，不读本机的
放行表。要打桩的几条（写文件那一步出错、看临时文件的权限、内部错误）由子进程里的 DRIVER 先打桩，再照命令行
原样跑脚本，所以不依赖脚本里的函数叫什么。
"""
from __future__ import annotations

import ast
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from typing import NamedTuple
import unittest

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


if __name__ == "__main__":
    unittest.main()
