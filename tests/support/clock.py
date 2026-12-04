"""测试的计时只在这里定。

被测程序要的缩时参数照它自己的缩法给，不另起一套比例。
"""

import os


def _scale():
    raw = os.environ.get("ORCBOARD_TEST_TIME_SCALE", "").strip()
    if not raw:
        return 1.0
    try:
        value = float(raw)
    except ValueError:
        raise ValueError(f"ORCBOARD_TEST_TIME_SCALE 要是正数，现在是 {raw!r}") from None
    if not value > 0 or value == float("inf"):
        raise ValueError(f"ORCBOARD_TEST_TIME_SCALE 要是正数，现在是 {raw!r}")
    return value


# 给慢机器放宽：所有上限都乘它。
SCALE = _scale()

# 一次命令的上限（秒）。
COMMAND_TIMEOUT = 120 * SCALE

# 传给被测程序的轮询间隔（秒）。
POLL = 0.05

# relay.py 的生产轮询间隔。--poll-interval 小于它时，接力把 worker_error_window、worker_loop_timeout、
# worker_stall_timeout 和两组重试间隔按「默认值 × poll / 10」自己缩（relay.py 里的注释：keep the same
# number of observed polls）。
_RELAY_PRODUCTION_POLL = 10.0
_RELAY_RATIO = POLL / _RELAY_PRODUCTION_POLL

# 接力不跟着缩的三个，按同样的比例乘它们的默认值再给。默认值照 relay.py 的常量：
_RELAY_BLOCKED_RECHECK_SECONDS = 45.0  # BLOCKED_RECHECK_SECONDS
_RELAY_BLOCKED_PANE_CHANGING_CAP_SECONDS = 900.0  # BLOCKED_PANE_CHANGING_CAP_SECONDS
_RELAY_BACKGROUND_WAIT_CAP = 5400.0  # BACKGROUND_WAIT_CAP

# 起 relay.py 时要带的参数。别的上限（--worker-wait-timeout、--main-ci-max-wait 一类）不在这里：
# 哪张单的用例需要，就在那张单里显式压小。
RELAY_FAST = [
    "--poll-interval", str(POLL),
    "--blocked-recheck-seconds", str(_RELAY_BLOCKED_RECHECK_SECONDS * _RELAY_RATIO),
    "--blocked-pane-changing-cap-seconds", str(_RELAY_BLOCKED_PANE_CHANGING_CAP_SECONDS * _RELAY_RATIO),
    "--background-wait-cap", str(_RELAY_BACKGROUND_WAIT_CAP * _RELAY_RATIO),
]

# 起 watch.py 时要带的参数。
WATCH_FAST = [
    "--interval", str(POLL),
    "--quick-interval", str(POLL),
]
