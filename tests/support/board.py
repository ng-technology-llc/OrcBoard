"""测试里起一份看板，只经 HTTP 和它说话（#60）。

看板的采集、看守、CI 队列都是 `while True` 的守护线程，没有停的办法；放在测试进程里，用例结束、环境还原以后它们照样
跑。所以看板放在子进程（`tests/support/board_server.py`）里，清理时结束进程，线程跟着没了。

测试进程没了（被杀、超时）时，子进程的标准输入那头关掉，它自己退出。

子进程的环境是测试进程的（已经被 `tests/_isolation.py` 隔离过）加上 `run.fake_env()` 给的 `PATH` 和各假程序的
状态变量；另给它一份自己的数据目录（`ORCBOARD_STATE`），用例之间不共用发话记录和发件箱。不改测试进程的
`os.environ`。
"""

import http.client
import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path

from . import clock, run

_SERVER = Path(__file__).resolve().with_name("board_server.py")


class Board:
    """一份在跑的看板。`get`、`post` 回 `(状态码, JSON)`；`close()` 可以重复调。"""

    def __init__(self, process, port, state_dir, err_path):
        self._process = process
        self.port = port
        self.url = f"http://127.0.0.1:{port}"
        # 这份看板的 ORCBOARD_STATE 所在的目录：发话记录 sends.jsonl 在这里。
        self.state_dir = state_dir
        self._err_path = err_path

    def _request(self, method, path, body=None):
        # 照页面的样子：带 JSON 的 Content-Type 和同源的 Origin。
        headers = {"Content-Type": "application/json", "Origin": self.url}
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=clock.COMMAND_TIMEOUT)
        try:
            connection.request(method, path, body=data, headers=headers)
            response = connection.getresponse()
            raw = response.read()
        finally:
            connection.close()
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else None
        except ValueError:
            payload = raw.decode("utf-8", "replace")
        return response.status, payload

    def get(self, path):
        return self._request("GET", path)

    def post(self, path, body):
        return self._request("POST", path, body)

    def exited(self):
        """子进程是不是已经退出了。"""
        return self._process.poll() is not None

    def err_tail(self, lines=20):
        """看板标准错误的最后几行，给失败信息用。"""
        try:
            text = Path(self._err_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""
        return "\n".join(text.splitlines()[-lines:])

    def close(self):
        _stop(self._process)


def _signal_group(process, sig):
    try:
        os.killpg(process.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _stop(process):
    """先请它停，等一会儿还没退出就强行停；它起的子进程（盘点、herdr 调用）在同一组里，一起停。"""
    if process.poll() is None:
        _signal_group(process, signal.SIGTERM)
        try:
            process.wait(timeout=10 * clock.SCALE)
        except subprocess.TimeoutExpired:
            _signal_group(process, signal.SIGKILL)
            process.wait()
    # 看板已经退出，组里还剩的（它没等完的子进程）一并停掉，免得它们在用例结束后去调 tools/fake-bin。
    _signal_group(process, signal.SIGKILL)
    for pipe in (process.stdin, process.stdout):
        if pipe is not None:
            pipe.close()


def _read_port(process):
    """读子进程标准输出的第一行；上限 clock.COMMAND_TIMEOUT。读不到回 None。"""
    got = []
    reader = threading.Thread(target=lambda: got.append(process.stdout.readline()), daemon=True)
    reader.start()
    reader.join(clock.COMMAND_TIMEOUT)
    if not got:
        return None
    line = got[0].strip()
    if not line.startswith("port: "):
        return None
    try:
        return int(line[len("port: "):])
    except ValueError:
        return None


def start_board(test, *, tmp, audit_cwd=None, watch=False, ci=False, machines=False, remote_send=False,
                notify_now=False):
    """起一份看板，用 `test.addCleanup` 登记停掉它，返回 Board。起不来判测试失败。

    `machines` 起远程机器的采集，`remote_send` 起远程发件箱的发送，`notify_now` 让自动消息不等问题持续就发；
    都不给时和只有 `watch`、`ci` 的看板一样。"""
    tmp = Path(tmp)
    state_dir = tmp / "board-state"
    state_dir.mkdir(parents=True, exist_ok=True)
    session_temps = tmp / "session-temps"
    session_temps.mkdir(parents=True, exist_ok=True)
    err_path = tmp / "board.err"
    env = {
        **os.environ,
        **run.fake_env(),
        "AUDIT_SESSION_TEMP_DIR": str(session_temps),
        "ORCBOARD_STATE": str(state_dir / "state.json"),
    }
    argv = [sys.executable, "-I", "-B", str(_SERVER), "--tmp", str(tmp),
            "--audit-cwd", str(audit_cwd if audit_cwd is not None else tmp)]
    if watch:
        argv.append("--watch")
    if ci:
        argv.append("--ci")
    if machines:
        argv.append("--machines")
    if remote_send:
        argv.append("--remote-send")
    if notify_now:
        argv.append("--notify-now")
    with open(err_path, "wb") as err:
        process = subprocess.Popen(
            argv, cwd=tmp, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
            text=True, encoding="utf-8", errors="replace", start_new_session=True,
        )
    board = Board(process, None, state_dir, err_path)
    test.addCleanup(board.close)
    port = _read_port(process)
    if port is None:
        board.close()
        test.fail(f"看板没起来（退出码 {process.poll()}）：\n{board.err_tail()}")
    board.port = port
    board.url = f"http://127.0.0.1:{port}"
    return board
