#!/usr/bin/env python3
"""答题钩子的实测驱动（#1379，答题卡统一 T1）：用真实的 claude 交互会话逐项验证钩子。

用法：
    python3 tools/hooks/live_check.py                 # 全部场景
    python3 tools/hooks/live_check.py --only 1,2,6    # 只跑部分场景
    python3 tools/hooks/live_check.py --keep          # 保留临时目录，便于看 debug 日志

Claude Code 升级后重跑它，确认 PermissionRequest 钩子的行为没变。它不进
tools/check.sh：CI 机器上没有 claude；每个场景都会让 Haiku 真实回复一次，要花一点额度。

做法：每个场景在一个新的临时目录里起交互式 claude（伪终端里），钩子只配在该目录的
`.claude/settings.local.json`，`ORCBOARD_URL` 指向本脚本起的假看板，
`HERDR_PANE_ID` 设成假值。不碰 `~/.claude/settings.json` 和正在跑的看板。
claude 自己会在 `~/.claude.json` 里给这些临时目录记一条「已信任」，别的都不写。

场景（编号对应单子验收的 1 到 7）：
  1  卡片立即出现；看板给答案后卡片收起，工具结果是那份答案
  2  终端先答：钩子 2 秒内退出并报 by: terminal，answers 与终端所选一致
  3  两道题、其中一道多选、一道自己写，一次交齐
  4  decline：领队收到的工具结果原文
  5  脚本路径写错／脚本中途抛异常／输出半截 JSON，卡片照常可答（另附不加外壳的对照）
  6  1 和 2 在 --permission-mode auto 下各再跑一次
  7  timeout: 86400 在 debug 日志里的情况
"""

import argparse
import fcntl
import json
import os
import pty
import re
import select
import shutil
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "ask_card_hook.py"
PANE = "live-check-pane"
CARD_FOOTER = "Entertoselect"  # 提问卡底部「Enter to select」去掉空白后的样子

SINGLE = [
    {
        "question": "Which color?",
        "header": "Color",
        "multiSelect": False,
        "options": [
            {"label": "Red", "description": "Choose red"},
            {"label": "Blue", "description": "Choose blue"},
        ],
    }
]
MULTI = [
    {
        "question": "Which shape?",
        "header": "Shape",
        "multiSelect": False,
        "options": [
            {"label": "Circle", "description": "Round"},
            {"label": "Square", "description": "Four sides"},
        ],
    },
    {
        "question": "Which toppings?",
        "header": "Toppings",
        "multiSelect": True,
        "options": [
            {"label": "Cheese", "description": "Dairy"},
            {"label": "Ham", "description": "Meat"},
            {"label": "Olives", "description": "Fruit"},
        ],
    },
]


def prompt_for(questions):
    return (
        "Call the AskUserQuestion tool exactly once with exactly this questions argument, "
        "then reply with one short sentence and stop: " + json.dumps(questions, ensure_ascii=False)
    )


def shell_command(script):
    return f"/bin/sh -c 'python3 \"{script}\" 2>/dev/null; exit 0'"


def clean(data):
    text = data.decode("utf-8", "replace")
    text = re.sub(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)", "", text)
    text = re.sub(r"\x1b\[[0-9;?<>=]*[ -/]*[@-~]", "", text)
    return re.sub(r"\x1b[()][A-Za-z0-9]", "", text)


def squash(text):
    return re.sub(r"\s+", "", text)


class FakeBoard:
    """假看板：记下每个请求；答案由驱动按需放出。"""

    def __init__(self):
        self.asks = []
        self.closes = []
        self.extra = {}
        self.lock = threading.Lock()
        board = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                now = time.monotonic()
                with board.lock:
                    if self.path == "/api/hook/ask":
                        board.asks.append({"t": now, "body": body, "headers": dict(self.headers)})
                        payload = dict(board.extra, track=True)
                    elif self.path == "/api/hook/ask-close":
                        board.closes.append({"t": now, "body": body})
                        payload = {"ok": True}
                    else:
                        payload = {"error": "not found"}
                data = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def release(self, **extra):
        with self.lock:
            self.extra = extra

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class Session:
    """伪终端里的一个交互式 claude 会话。"""

    def __init__(self, board, hook_command, mode="default", model="haiku", keep=False, settings_timeout=86400):
        self.board = board
        self.keep = keep
        self.dir = Path(os.path.realpath(tempfile.mkdtemp(prefix="hook-live-")))
        (self.dir / ".claude").mkdir()
        settings = {
            "hooks": {
                "PermissionRequest": [
                    {
                        "matcher": "AskUserQuestion",
                        "hooks": [{"type": "command", "command": hook_command, "timeout": settings_timeout}],
                    }
                ]
            }
        }
        (self.dir / ".claude" / "settings.local.json").write_text(json.dumps(settings), encoding="utf-8")
        self.debug_log = self.dir / "debug.log"
        env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR_", "HC_", "ORCBOARD_", "CLAUDE", "TERM_PROGRAM"))}
        env.update(
            TERM="xterm-256color",
            HERDR_PANE_ID=PANE,
            ORCBOARD_URL=board.url,
            CLAUDE_CODE_FORCE_SESSION_PERSISTENCE="1",  # 不开的话会话记录不落盘
        )
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 160, 0, 0))
        self.proc = subprocess.Popen(
            ["claude", "--model", model, "--permission-mode", mode, "--debug-file", str(self.debug_log)],
            cwd=self.dir,
            env=env,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            close_fds=True,
        )
        os.close(slave)
        self.master = master
        self.buf = bytearray()
        self.lock = threading.Lock()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        self._start_up()

    def _read(self):
        while True:
            try:
                ready, _, _ = select.select([self.master], [], [], 0.2)
                if not ready:
                    if self.proc.poll() is not None:
                        return
                    continue
                data = os.read(self.master, 65536)
            except OSError:
                return
            if not data:
                return
            with self.lock:
                self.buf.extend(data)

    def mark(self):
        with self.lock:
            return len(self.buf)

    def text_since(self, mark=0):
        with self.lock:
            return squash(clean(bytes(self.buf[mark:])))

    def wait_for(self, needle, since=0, timeout=90):
        needle = squash(needle)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if needle in self.text_since(since):
                return True
            if self.proc.poll() is not None:
                break
            time.sleep(0.2)
        return False

    def send(self, data):
        os.write(self.master, data if isinstance(data, bytes) else data.encode("utf-8"))

    def submit(self, text):
        self.send(text)
        time.sleep(1)  # 立刻跟回车会被当成粘贴的一部分
        self.send(b"\r")

    def _start_up(self):
        if not self.wait_for("Yes,Itrustthisfolder", timeout=60):
            raise AssertionError("没等到信任目录的对话框：\n" + self.text_since()[-600:])
        time.sleep(2)  # 对话框刚画出来时按键会丢
        self.send(b"\x1b[B")  # 默认停在「No, exit」，往下一格选「Yes」
        time.sleep(1)
        self.send(b"\r")
        if not self.wait_for("Haiku", since=self.mark(), timeout=60):
            time.sleep(5)
        time.sleep(3)

    def ask(self, questions, timeout=120):
        """让模型发起一次提问，等到原生卡出现；回这次提问之前的输出位置。"""
        start = self.mark()
        self.submit(prompt_for(questions))
        if not self.wait_for(CARD_FOOTER, since=start, timeout=timeout):
            raise AssertionError("原生提问卡没有出现：\n" + self.text_since(start)[-800:])
        return start

    def transcript(self):
        """这个会话的会话记录文件：先看钩子登记里报的路径；钩子没跑起来时按目录名去找。"""
        if self.board.asks:
            path = self.board.asks[0]["body"].get("transcript_path")
            if path:
                return Path(path)
        folder = Path.home() / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(self.dir))
        files = sorted(folder.glob("*.jsonl"), key=lambda p: p.stat().st_mtime) if folder.is_dir() else []
        return files[-1] if files else None

    def ask_results(self):
        """会话记录里 AskUserQuestion 的结果：[{content, tool_use_result}]。"""
        path = self.transcript()
        if not path or not path.exists():
            return []
        use_ids, found = set(), []
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            message = record.get("message")
            content = message.get("content") if isinstance(message, dict) else None
            if not isinstance(content, list):
                continue
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and block.get("name") == "AskUserQuestion":
                    use_ids.add(block.get("id"))
                elif block.get("type") == "tool_result" and block.get("tool_use_id") in use_ids:
                    found.append({"content": block.get("content"), "tool_use_result": record.get("toolUseResult")})
        return found

    def wait_result(self, timeout=60):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            results = self.ask_results()
            if results:
                return results[0]
            time.sleep(0.5)
        raise AssertionError("会话记录里一直没有这次提问的结果")

    def card_gone(self, start):
        """卡片收起：安静 3 秒后，最后收到的屏幕内容里不再有卡片底栏。"""
        time.sleep(3)
        quiet_from = self.mark()
        time.sleep(3)
        tail = self.text_since(quiet_from)
        return CARD_FOOTER not in tail

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        try:
            os.close(self.master)
        except OSError:
            pass
        self.board.stop()
        if not self.keep:
            shutil.rmtree(self.dir, ignore_errors=True)

    def debug_lines(self, *patterns):
        if not self.debug_log.exists():
            return []
        rx = re.compile("|".join(patterns), re.IGNORECASE)
        return [ln[:300] for ln in self.debug_log.read_text(encoding="utf-8", errors="replace").splitlines() if rx.search(ln)]


class Report:
    def __init__(self):
        self.failed = []

    def line(self, text):
        print("   " + text, flush=True)

    def check(self, ok, what):
        print(f"   [{'ok' if ok else 'FAIL'}] {what}", flush=True)
        if not ok:
            raise AssertionError(what)


def new_session(opts, hook_command=None, mode="default", **kw):
    return Session(FakeBoard(), hook_command or shell_command(HOOK), mode=mode, model=opts.model, keep=opts.keep, **kw)


def scenario_board_answers(opts, rep, mode="default"):
    s = new_session(opts, mode=mode)
    try:
        started = time.monotonic()
        start = s.ask(SINGLE)
        shown = time.monotonic()
        rep.line(f"卡片出现，距提交 {shown - started:.1f} 秒；看板已收到登记 {len(s.board.asks)} 次，答案还没放出")
        # 钩子和原生卡是同时起的：机器忙时钩子的第一次登记可能比卡片晚几百毫秒，给它 15 秒。
        deadline = time.monotonic() + 15
        while not s.board.asks and time.monotonic() < deadline:
            time.sleep(0.1)
        rep.check(len(s.board.asks) >= 1, "钩子向看板登记了这次提问（答案放出之前）")
        if s.board.asks[0]["t"] > shown:
            rep.line(f"登记比卡片晚 {s.board.asks[0]['t'] - shown:.2f} 秒")
        asked = s.board.asks[0]["body"]
        rep.check(asked["pane"] == PANE and asked["questions"][0]["question"] == "Which color?", "登记里有 pane 和原题")
        rep.check("origin" not in {k.lower() for k in s.board.asks[0]["headers"]}, "登记不带 Origin")
        answers = {"Which color?": "Blue"}
        s.board.release(answers=answers)
        result = s.wait_result()
        rep.line("工具结果：" + json.dumps(result, ensure_ascii=False)[:400])
        rep.check((result["tool_use_result"] or {}).get("answers") == answers, "工具结果里的 answers 就是看板给的那份")
        rep.check(s.card_gone(start), "看板答完后终端卡收起")
        rep.check(not s.board.closes, "钩子交出答案后不再报 ask-close")
    finally:
        s.close()


def scenario_terminal_first(opts, rep, mode="default"):
    s = new_session(opts, mode=mode)
    try:
        s.ask(SINGLE)
        deadline = time.monotonic() + 30
        while len(s.board.asks) < 2 and time.monotonic() < deadline:
            time.sleep(0.2)
        beats = len(s.board.asks)
        pressed = time.monotonic()
        s.send(b"\r")  # 光标在第 1 项（Red）
        deadline = time.monotonic() + 30
        while not s.board.closes and time.monotonic() < deadline:
            time.sleep(0.1)
        rep.check(bool(s.board.closes), "钩子报了 ask-close")
        close = s.board.closes[0]
        lag = close["t"] - pressed
        rep.line(f"终端按下回车后 {lag:.1f} 秒收到 ask-close：{json.dumps(close['body'], ensure_ascii=False)}")
        rep.check(lag <= 2.0, "按下后 2 秒内报 close")
        rep.check(close["body"]["by"] == "terminal", "by 是 terminal")
        result = s.wait_result()
        rep.line("终端所选的工具结果：" + json.dumps(result, ensure_ascii=False)[:400])
        terminal_answers = (result["tool_use_result"] or {}).get("answers")
        rep.check(close["body"].get("answers") == terminal_answers == {"Which color?": "Red"}, "close 的 answers 与终端所选一致")
        time.sleep(2.5)
        late = len(s.board.asks)
        time.sleep(2.5)
        rep.check(len(s.board.asks) == late, f"钩子已退出，不再心跳（心跳共 {late} 次，登记时 {beats} 次）")
    finally:
        s.close()


def scenario_two_questions(opts, rep):
    s = new_session(opts)
    try:
        s.ask(MULTI)
        answers = {"Which shape?": "Hexagon (typed by the board, not an option)", "Which toppings?": "Cheese, Olives"}
        s.board.release(answers=answers)
        result = s.wait_result()
        rep.line("工具结果：" + json.dumps(result, ensure_ascii=False)[:500])
        rep.check((result["tool_use_result"] or {}).get("answers") == answers, "两道题（一道多选、一道自己写）一次交齐")
    finally:
        s.close()


def scenario_decline(opts, rep):
    s = new_session(opts)
    try:
        s.ask(SINGLE)
        message = "Owner 不回答这几道题，请按你的判断继续"
        s.board.release(decline=message)
        result = s.wait_result()
        rep.line("领队收到的工具结果原文：" + json.dumps(result, ensure_ascii=False)[:500])
        rep.check(message in json.dumps(result, ensure_ascii=False, default=str), "工具结果里有 decline 原话")
    finally:
        s.close()


BROKEN_VARIANTS = {
    "脚本路径写错": lambda d: shell_command("/nonexistent/ask_card_hook.py"),
    "脚本中途抛异常": lambda d: shell_command(_write(d, "crash.py", "import sys, time\nsys.stdin.read()\ntime.sleep(1)\nraise RuntimeError('boom')\n")),
    "输出半截 JSON": lambda d: shell_command(
        _write(d, "half.py", "import sys\nsys.stdin.read()\nsys.stdout.write('{\"hookSpecificOutput\": {\"hookEventName\": \"PermissionRequest\", \"decision\": {\"beha')\n")
    ),
}


def _write(directory, name, body):
    path = Path(directory) / name
    path.write_text(body, encoding="utf-8")
    return str(path)


def scenario_broken_hook(opts, rep):
    scratch = tempfile.mkdtemp(prefix="hook-live-scripts-")
    try:
        for name, make in BROKEN_VARIANTS.items():
            rep.line(f"—— {name}")
            s = new_session(opts, hook_command=make(scratch))
            try:
                s.ask(SINGLE)
                time.sleep(2)
                s.send(b"\r")
                result = s.wait_result()
                rep.line("终端作答的工具结果：" + json.dumps(result, ensure_ascii=False)[:300])
                rep.check((result["tool_use_result"] or {}).get("answers") == {"Which color?": "Red"}, f"{name}：卡片照常可答")
            finally:
                s.close()
        # 对照：不加外壳时脚本路径写错会怎样（只记录，不判定）。
        rep.line("—— 对照：不加外壳、脚本路径写错（只记录现象，不判定）")
        s = new_session(opts, hook_command="python3 /nonexistent/ask_card_hook.py")
        try:
            start = s.mark()
            s.submit(prompt_for(SINGLE))
            appeared = s.wait_for(CARD_FOOTER, since=start, timeout=60)
            rep.line(f"原生卡出现：{appeared}")
            if appeared:
                time.sleep(2)
                s.send(b"\r")
                try:
                    rep.line("在终端作答后的工具结果：" + json.dumps(s.wait_result(timeout=30), ensure_ascii=False)[:300])
                except AssertionError:
                    rep.line("在终端作答后 30 秒内会话记录里没有这次提问的结果")
            for ln in s.debug_lines(r"PermissionRequest.*(status|finished|error)")[:3]:
                rep.line("debug：" + ln)
        finally:
            s.close()
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def scenario_timeout(opts, rep):
    s = new_session(opts)
    try:
        s.ask(SINGLE)
        s.board.release(answers={"Which color?": "Red"})
        s.wait_result()
        lines = s.debug_lines(r"PermissionRequest:AskUserQuestion")
        for ln in lines[:4]:
            rep.line("debug：" + ln)
        rep.check(any("finished with status 0" in ln for ln in lines), "timeout: 86400 的设置被接受，钩子正常跑完")
        errors = s.debug_lines(r"(invalid|error).*(settings|hooks?).*timeout", r"timeout.*(invalid|exceed|too large|capped|clamp)")
        rep.check(not errors, "debug 日志里没有关于 timeout 被拒绝或封顶的提示")
    finally:
        s.close()
    # 对照：一个只给 4 秒的钩子在 4 秒时被取消，日志里写出的是实际生效的毫秒数，证明单位是秒、会被照办。
    s = new_session(opts, hook_command="/bin/sh -c 'sleep 12; exit 0'", settings_timeout=4)
    try:
        s.ask(SINGLE)
        time.sleep(6)
        lines = s.debug_lines(r"timed out after")
        for ln in lines[:2]:
            rep.line("对照 debug：" + ln)
        rep.check(any("timed out after 4000ms" in ln for ln in lines), "对照：timeout: 4 在日志里是 4000ms，钩子被取消后原生卡仍在")
        rep.check(CARD_FOOTER in s.text_since(s.mark() - 3000), "对照：钩子被取消后卡片仍可答")
    finally:
        s.close()
    rep.line("说明：日志只在超时那一刻写出生效值；86400 秒（24 小时）不等，只确认被接受、没有被拒绝或封顶的提示。")


def scenario_auto(opts, rep):
    rep.line("—— auto 模式下的场景 1")
    scenario_board_answers(opts, rep, mode="auto")
    rep.line("—— auto 模式下的场景 2")
    scenario_terminal_first(opts, rep, mode="auto")


SCENARIOS = {
    "1": ("卡片立即出现，看板答完后卡片收起", scenario_board_answers),
    "2": ("终端先答，钩子报 by: terminal", scenario_terminal_first),
    "3": ("两道题（含多选、自己写）一次交齐", scenario_two_questions),
    "4": ("decline 的工具结果原文", scenario_decline),
    "5": ("脚本路径错／中途抛异常／半截 JSON，卡片照常可答", scenario_broken_hook),
    "6": ("auto 模式下的 1 和 2", scenario_auto),
    "7": ("timeout: 86400 的实际情况", scenario_timeout),
}


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--only", default=",".join(SCENARIOS), help="要跑的场景编号，逗号分隔")
    parser.add_argument("--model", default="haiku")
    parser.add_argument("--keep", action="store_true", help="保留临时目录")
    opts = parser.parse_args()
    if not shutil.which("claude"):
        print("找不到 claude 命令：实测驱动只能在装了 Claude Code 的机器上跑", file=sys.stderr)
        return 2
    failed = []
    for key in [k.strip() for k in opts.only.split(",") if k.strip()]:
        if key not in SCENARIOS:
            print(f"没有场景 {key}", file=sys.stderr)
            return 2
        title, fn = SCENARIOS[key]
        print(f"== 场景 {key}：{title}", flush=True)
        rep = Report()
        try:
            fn(opts, rep)
            print(f"== 场景 {key} 通过", flush=True)
        except AssertionError as exc:
            failed.append(key)
            print(f"== 场景 {key} 失败：{exc}", flush=True)
    print("全部通过" if not failed else "失败的场景：" + ",".join(failed))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
