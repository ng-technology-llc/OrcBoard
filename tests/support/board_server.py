"""测试里起的那份看板的子进程入口（#60），不是测试。

`python3 -I -B tests/support/board_server.py --tmp <目录> --audit-cwd <目录> [--watch] [--ci] [--machines]
[--remote-send] [--notify-now]`

只由 `tests/support/board.py` 的 `start_board` 起。照 `web/app.py` 的 `main` 接，但只接采集和清理两样：不整份起
`server.py`，页面构建、用量、网页推送、模型推理这几个后台和终端动作无关，还会碰到测试外的东西。推理器只建不起线程，
`agy` 探测关掉。起好后往标准输出打恰好一行 `port: <端口>`，然后一直服务；服务的日志写标准错误。

这里设的模块变量和 `Handler` 的类属性都是这个子进程自己的，进程结束就没了，不用还原。
"""

import argparse
import http.server
import logging
import os
import sys
import threading
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parents[2]
# `-I` 不把脚本目录放进 sys.path：看板的模块从检出根目录导入。
sys.path.insert(0, str(CHECKOUT))

import infer  # noqa: E402
import jobs.inferrer  # noqa: E402
import resources  # noqa: E402
import web.access  # noqa: E402
import web.app  # noqa: E402
import web.handler  # noqa: E402


def _exit_when_parent_gone():
    sys.stdin.read()
    os._exit(0)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--tmp", required=True)
    parser.add_argument("--audit-cwd", required=True)
    parser.add_argument("--watch", action="store_true")
    parser.add_argument("--ci", action="store_true")
    # 远程机器的采集线程（照 web/app.py 的 main）；不给时 /api/board 里没有远程机器。
    parser.add_argument("--machines", action="store_true")
    # 远程发件箱的发送线程：远程答选择框的按键只由它按，不开它按键永远发不出去。
    parser.add_argument("--remote-send", action="store_true")
    # 自动消息不等问题持续 180 秒（auto_notify.DEBOUNCE_SECONDS）就发：测试等不起。
    parser.add_argument("--notify-now", action="store_true")
    args = parser.parse_args(argv)
    tmp = Path(args.tmp)

    # 测试进程不管怎么没了（被杀、超时），标准输入那头就关了：看板跟着退出，不留下来。
    threading.Thread(target=_exit_when_parent_gone, daemon=True).start()

    logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(asctime)s %(name)s %(message)s")

    # 不这样做，每轮采集都会经 shutil.which("agy") 找到 tools/fake-bin/agy 去跑（jobs/poll.py 的 tick、infer.py）。
    infer._agy_cache_until = float("inf")
    infer._agy_cache_models = []

    if args.notify_now:
        import auto_notify

        auto_notify.DEBOUNCE_SECONDS = 0

    poller = web.app.Poller()
    # 采集首轮对每个工作区调 inferrer.mark；Inferrer 的构造只建定位器和读取器，不起它的线程。
    poller.inferrer = jobs.inferrer.Inferrer(poller)
    poller.start()
    if args.machines:
        poller.machines.start()
    if args.remote_send:
        poller.remote_send.start()

    board = resources.Resources(
        audit=CHECKOUT / "skills" / "lead" / "scripts" / "audit.py",
        audit_cwd=Path(args.audit_cwd),
        seen_path=tmp / "seen.json",
        keep_path=tmp / "keep.json",
        clean_log_path=tmp / "clean.log",
    )
    web.handler.Handler.poller = poller
    web.handler.Handler.resources = board

    if args.watch:
        web.app.Watch(poller).start()
    if args.ci:
        web.handler.Handler.ci = web.app.ci_queue.CIQueue(
            lambda: web.app._board_repos(poller), store=tmp / "ci-repos.json"
        )
        web.handler.Handler.ci.start()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), web.handler.Handler)
    port = server.server_address[1]
    # 看板只认 Host、Origin 是 127.0.0.1:<它的端口> 的请求，端口照 web/access.py 的 PORT；这里的端口是现分的。
    web.access.PORT = port
    sys.stdout.write(f"port: {port}\n")
    sys.stdout.flush()
    # 端口说完了：之后谁往标准输出写都进标准错误那份文件，不会写满没人读的管道把看板卡住。
    os.dup2(2, 1)
    server.serve_forever()


if __name__ == "__main__":
    main()
