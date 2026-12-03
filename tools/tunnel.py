"""orcboard tunnel on <ssh target> [--local-port N] | off | status (#2164).

On a Mac, keep an SSH forward open to the board on another machine (one without a desktop, whose board
listens only on its own 127.0.0.1). A launchd agent runs
`ssh -N -L 127.0.0.1:<local port>:127.0.0.1:7788 <target>` with KeepAlive, so the forward comes back by itself after
either machine restarts; the browser opens http://127.0.0.1:<local port>/.

The job has its own label: the board's own launchd job (orcboard) is never read or touched.
"""

import os
import plistlib
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

LABEL = "orcboard-tunnel"
DEFAULT_LOCAL_PORT = 7789
REMOTE_PORT = 7788
WAIT_SECONDS = 15
POLL_SECONDS = 0.5
BOOTSTRAP_TRIES = 5
LOG_TAIL = 5

USAGE = """用法：
  orcboard tunnel on <ssh 目标> [--local-port 7789]   装常驻转发，浏览器打开 http://127.0.0.1:7789/
  orcboard tunnel off                                 卸掉转发任务
  orcboard tunnel status                              转发任务装没装、本地端口答不答话"""


def platform():
    return os.environ.get("ORCBOARD_PLATFORM") or ("darwin" if sys.platform == "darwin" else "linux")


def domain():
    return f"gui/{os.getuid()}"


def plist_path():
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def log_path():
    """Next to the board's own state and log (ORCBOARD_STATE's directory)."""
    state = os.environ.get("ORCBOARD_STATE") or "~/.local/state/orcboard/state.json"
    return Path(state).expanduser().parent / "tunnel.log"


def ssh_args(target, local_port):
    """Listen only on the Mac's loopback, forward only to the other machine's loopback."""
    return [
        "/usr/bin/ssh", "-N",
        "-o", "BatchMode=yes",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
        "-L", f"127.0.0.1:{local_port}:127.0.0.1:{REMOTE_PORT}",
        target,
    ]


def plist_config(target, local_port):
    log = str(log_path())
    return {
        "Label": LABEL,
        "ProgramArguments": ssh_args(target, local_port),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }


def launchctl(*args):
    return subprocess.run(["launchctl", *args], capture_output=True, text=True)


def loaded():
    return launchctl("print", f"{domain()}/{LABEL}").returncode == 0


def wait_gone(seconds=10):
    """bootout returns before launchd has finished unloading; a bootstrap in that gap fails with `5: Input/output
    error` (#635)."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not loaded():
            return True
        time.sleep(0.2)
    return not loaded()


def probe(local_port):
    """`ok` when the board answers, `forbidden` on 403, `http <code>` on another HTTP error, None when nothing
    answers. HTTPError is an OSError: it is caught first, or a 403 would read as "nothing answers"."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{local_port}/api/board", timeout=2):
            return "ok"
    except urllib.error.HTTPError as exc:
        return "forbidden" if exc.code == 403 else f"http {exc.code}"
    except OSError:
        return None


def address(local_port):
    return f"http://127.0.0.1:{local_port}/"


def forbidden_hint(local_port):
    hosts = f"127.0.0.1:{local_port},localhost:{local_port}"
    return (f"转发通了，但对面的看板返回 403：它的单元里缺 ORCBOARD_ALLOWED_HOSTS（要含 {hosts}）。\n"
            f"在对面那台机器上重跑 install.sh，或者跑：ORCBOARD_ALLOWED_HOSTS={hosts} orcboard autostart on")


def tail(path, lines=LOG_TAIL):
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [line for line in text.splitlines() if line.strip()][-lines:]


def check_login(target):
    """Try `ssh -o BatchMode=yes -o ConnectTimeout=10 <target> true`; True when it logs in. On failure print ssh's
    own error first (a host-key problem is not fixed by ssh-copy-id), then the hint."""
    try:
        out = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", target, "true"],
                             capture_output=True, text=True, timeout=60)
    except FileNotFoundError:
        print("找不到 ssh。")
        return False
    except subprocess.TimeoutExpired:
        print(f"ssh {target} 60 秒没有结束。")
        out = None
    if out is not None and out.returncode == 0:
        return True
    if out is not None:
        error = (out.stderr or out.stdout or "").rstrip("\n")
        if error:
            print(error)
        print(f"ssh 免密登录 {target} 没通（退出码 {out.returncode}）。")
    print(f"先配好免密登录：ssh-copy-id {target}，再确认 ssh {target} true 不用输密码就能结束，然后重跑本命令。")
    print("什么也没写。")
    return False


def bootstrap(plist):
    for attempt in range(1, BOOTSTRAP_TRIES + 1):
        out = launchctl("bootstrap", domain(), str(plist))
        if out.returncode == 0:
            return True
        reason = (out.stderr or out.stdout).strip()
        if "5: Input/output error" not in reason or attempt == BOOTSTRAP_TRIES:
            print(f"launchctl bootstrap 失败：{reason}")
            print(f"手工重试：launchctl bootstrap {domain()} {plist}")
            return False
        time.sleep(1)
    return False


def on(target, local_port):
    if not check_login(target):
        return 1
    plist = plist_path()
    log = log_path()
    if loaded():
        launchctl("bootout", f"{domain()}/{LABEL}")
        wait_gone()
    plist.parent.mkdir(parents=True, exist_ok=True)
    log.parent.mkdir(parents=True, exist_ok=True)
    plist.write_bytes(plistlib.dumps(plist_config(target, local_port)))
    if not bootstrap(plist):
        return 1

    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        result = probe(local_port)
        if result == "ok":
            print(f"转发已开：打开 {address(local_port)}（{target} 上的看板；掉线后 launchd 自己重连）")
            print(f"关掉：orcboard tunnel off（{plist}）")
            return 0
        if result == "forbidden":
            print(forbidden_hint(local_port))
            return 1
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(POLL_SECONDS, remaining))

    print(f"转发任务装好了，但 {WAIT_SECONDS} 秒内 {address(local_port)} 没有答话"
          f"{'（最后一次：' + result + '）' if result else ''}。")
    print(f"任务留着，launchd 会接着重试。转发日志：{log}")
    lines = tail(log)
    if lines:
        print("日志最后几行：")
        for line in lines:
            print(f"  {line}")
    print(f"也看看对面的看板起没起来：ssh {target} orcboard status")
    return 1


def off():
    plist = plist_path()
    was_loaded = loaded()
    if was_loaded:
        launchctl("bootout", f"{domain()}/{LABEL}")
    existed = plist.exists()
    plist.unlink(missing_ok=True)
    print("转发已关。" if was_loaded or existed else "转发本来就没装。")
    return 0


def installed_port():
    """The local port in the installed plist's `-L`, else the default."""
    try:
        args = plistlib.loads(plist_path().read_bytes()).get("ProgramArguments") or []
    except Exception:
        return DEFAULT_LOCAL_PORT
    for arg in args:
        m = re.fullmatch(r"127\.0\.0\.1:(\d+):127\.0\.0\.1:\d+", str(arg))
        if m:
            return int(m[1])
    return DEFAULT_LOCAL_PORT


def status():
    plist = plist_path()
    is_loaded = loaded()
    if is_loaded:
        print(f"转发任务：已装，在运行（{domain()}/{LABEL}）")
    elif plist.exists():
        print(f"转发任务：plist 在（{plist}），但 launchd 里没有它")
    else:
        print("转发任务：没装。开：orcboard tunnel on <ssh 目标>")
    local_port = installed_port()
    result = probe(local_port)
    if result == "ok":
        print(f"{address(local_port)}：答话")
    elif result == "forbidden":
        print(f"{address(local_port)}：返回 403")
        print(forbidden_hint(local_port))
    elif result:
        print(f"{address(local_port)}：答了 {result}")
    else:
        print(f"{address(local_port)}：没答话" + (f"，看转发日志 {log_path()}" if is_loaded else ""))
    return 0


def parse_on(args):
    """(target, local_port) or None when the arguments are wrong."""
    target = None
    local_port = DEFAULT_LOCAL_PORT
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--local-port" and i + 1 < len(args):
            value = args[i + 1]
            i += 2
        elif arg.startswith("--local-port="):
            value = arg.split("=", 1)[1]
            i += 1
        elif not arg.startswith("-") and target is None:
            target = arg
            i += 1
            continue
        else:
            return None
        if not value.isdigit() or not 1 <= int(value) <= 65535:
            return None
        local_port = int(value)
    return (target, local_port) if target else None


def main(args):
    if platform() != "darwin":
        print("orcboard tunnel 只在 Mac 上用：它在 Mac 上开一条到另一台机器看板的 SSH 转发。")
        return 2
    cmd = args[0] if args else ""
    if cmd == "on":
        parsed = parse_on(args[1:])
        if parsed is None:
            print(USAGE)
            return 2
        return on(*parsed)
    if cmd == "off" and len(args) == 1:
        return off()
    if cmd == "status" and len(args) == 1:
        return status()
    print(USAGE)
    return 0 if cmd in ("-h", "--help", "help") else 2
