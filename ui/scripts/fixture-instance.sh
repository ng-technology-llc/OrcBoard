#!/usr/bin/env bash
# 真后台夹具实例（S08）：拷一份 tests/fixtures/e2e 夹具世界的状态到临时目录，
# 用 orcboard ui-build --dir 编一份页面产物，起一个非只读的 server.py。
# PATH 最前放记录型假 herdr（tools/rec-bin），它只记录调用、不执行真 herdr。
#
# 用法：ui/scripts/fixture-instance.sh <端口>
#   端口须为 1024–65535 的整数，且不能是 7788（线上看板，直接拒绝，退出码 2）。
#
# 启动成功后在 stdout 打印三行（便于脚本读取）：
#   FIXTURE_URL=http://127.0.0.1:<端口>
#   FIXTURE_REC_LOG=<记录型假 herdr 的记录文件>
#   FIXTURE_WORK=<临时目录>
# 之后一直运行，直到 Ctrl-C 或 SIGTERM；退出时停掉服务并删除临时目录。
# 不读写 ~/.local/state/orcboard/、不碰 7788：HOME 指向临时目录，状态与记录都在临时目录里。
#
# 认准自己的进程（#1917 U·四·F1）：开头先确认端口空着；就绪要等到监听这个端口的就是自己起的 server.py，
# 再看 /api/health。端口上是别人的服务时退出码 1、不打印 FIXTURE_URL。
# 页面从 HEAD 编（git archive HEAD:ui），ui/ 下没提交的改动编不进去，检测到时在 stderr 打一行警告（F2）。
# 页面依赖装在夹具自己的缓存里，不和线上看板共用 ~/.cache/orcboard/ui-deps（E2 T-支架）；
# 可用 ORCBOARD_FIXTURE_UI_DEPS_DIR 另指。
# 拷出的对话记录按「现在减 5 分钟」整体平移时间（F3）：对话只留 7 天，夹具里写死的日子过了就读不到；仓库里的夹具不改。

set -euo pipefail

PORT_ARG="${1:-}"
if [[ -z "$PORT_ARG" ]]; then
  echo "用法：ui/scripts/fixture-instance.sh <端口>" >&2
  exit 2
fi
if ! [[ "$PORT_ARG" =~ ^[0-9]+$ ]]; then
  echo "端口不是整数：$PORT_ARG" >&2
  exit 2
fi
PORT=$((10#$PORT_ARG))
if (( PORT < 1024 || PORT > 65535 )); then
  echo "端口超出范围（1024–65535）：$PORT" >&2
  exit 2
fi
if (( PORT == 7788 )); then
  echo "拒绝：7788 是线上看板，夹具实例不许用它" >&2
  exit 2
fi

# 端口上已经有服务在监听（不管是不是看板）就不起：不然第一下 /api/health 应答的是别人
if (echo > "/dev/tcp/127.0.0.1/$PORT") 2>/dev/null; then
  echo "端口 $PORT 已有别的服务在监听，夹具实例不起；换一个空着的端口" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
UI_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
REPO="$(cd "$UI_DIR/.." && pwd)"
FIXTURE_SRC="$REPO/tests/fixtures/e2e"

# 这几个变量若从外面带进来，会让实例变成只读、或让假 herdr 去执行真命令：一律清掉
unset ORCBOARD_READONLY ORCBOARD_REC_REAL_PATH ORCBOARD_ALLOWED_HOSTS ORCBOARD_PROFILE_SECONDS

WORK="$(mktemp -d "${TMPDIR:-/tmp}/orcboard-fixture.XXXXXX")"
SERVER_PID=""

cleanup() {
  if [[ -n "$SERVER_PID" ]] && kill -0 "$SERVER_PID" 2>/dev/null; then
    kill "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

mkdir -p "$WORK/state"
cp "$FIXTURE_SRC/state.json" "$WORK/state/state.json"
cp -R "$FIXTURE_SRC/home" "$WORK/home"
printf '{"devices": [], "hosts": []}\n' > "$WORK/remote.json"

# 拷出的对话记录（*.jsonl）整体平移时间：最晚一条落在现在减 5 分钟，各条先后和间隔不变
python3 - "$WORK/home" <<'PY'
import json, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

files = sorted(Path(sys.argv[1]).rglob("*.jsonl"))
rows = {}
latest = None
for path in files:
    rows[path] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        rows[path].append(row)
        raw = row.get("timestamp") if isinstance(row, dict) else None
        if isinstance(raw, str):
            stamp = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            latest = stamp if latest is None or stamp > latest else latest
if latest is not None:
    shift = datetime.now(timezone.utc) - timedelta(minutes=5) - latest
    for path, items in rows.items():
        for row in items:
            raw = row.get("timestamp") if isinstance(row, dict) else None
            if isinstance(raw, str):
                moved = datetime.fromisoformat(raw.replace("Z", "+00:00")) + shift
                row["timestamp"] = moved.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in items), encoding="utf-8")
PY

# 编页面产物：发布器从 HEAD 导出 ui/ 再编，产物落在 $WORK/ui
cd "$REPO"
if [[ -n "$(git -C "$REPO" status --porcelain -- ui 2>/dev/null)" ]]; then
  echo "!!! 警告：ui/ 有未提交的改动。页面从 HEAD 编，这些改动不在夹具实例里；改坏实验要先提交到临时分支再跑 !!!" >&2
fi
DEPS_DIR="${ORCBOARD_FIXTURE_UI_DEPS_DIR:-$HOME/.cache/orcboard/fixture-ui-deps}"
if ! ORCBOARD_UI_DEPS_DIR="$DEPS_DIR" python3 "$REPO/orcboard" ui-build --dir "$WORK/ui" > "$WORK/ui-build.log" 2>&1; then
  echo "ui-build 失败：" >&2
  cat "$WORK/ui-build.log" >&2
  exit 1
fi
if [[ ! -f "$WORK/ui/current/index.html" ]]; then
  echo "ui-build 没有产出页面（HEAD 上可能没有 ui/）：" >&2
  cat "$WORK/ui-build.log" >&2
  exit 1
fi

# 起非只读的 server.py。HOME 指向临时目录，所有 ~ 路径都落在临时目录里。
env \
  PATH="$REPO/tools/rec-bin:$PATH" \
  HOME="$WORK/home" \
  ORCBOARD_PORT="$PORT" \
  ORCBOARD_STATE="$WORK/state/state.json" \
  ORCBOARD_REMOTE_CONFIG="$WORK/remote.json" \
  ORCBOARD_UI_DIR="$WORK/ui" \
  ORCBOARD_REC_LOG="$WORK/rec.log" \
  ORCBOARD_REC_FIXTURES="$FIXTURE_SRC" \
  python3 "$REPO/server.py" > "$WORK/server.log" 2>&1 &
SERVER_PID=$!

# 自己起的 server.py 是不是在监听端口：有 lsof 用 lsof（macOS），没有就查 /proc（Linux 的 CI 机器）
server_listens() {
  if command -v lsof >/dev/null 2>&1; then
    lsof -nP -a -p "$SERVER_PID" -iTCP:"$PORT" -sTCP:LISTEN -t >/dev/null 2>&1
    return
  fi
  python3 - "$SERVER_PID" "$PORT" <<'PY'
import os, sys
pid, port = sys.argv[1], int(sys.argv[2])
inodes = set()
for table in ("/proc/net/tcp", "/proc/net/tcp6"):
    try:
        lines = open(table, encoding="ascii").read().splitlines()[1:]
    except OSError:
        continue
    for line in lines:
        cols = line.split()
        if len(cols) > 9 and cols[3] == "0A" and int(cols[1].rsplit(":", 1)[1], 16) == port:
            inodes.add(f"socket:[{cols[9]}]")
fd_dir = f"/proc/{pid}/fd"
try:
    fds = os.listdir(fd_dir)
except OSError:
    sys.exit(1)
for fd in fds:
    try:
        if os.readlink(os.path.join(fd_dir, fd)) in inodes:
            sys.exit(0)
    except OSError:
        pass
sys.exit(1)
PY
}

ready=0
for _ in $(seq 1 120); do
  if ! kill -0 "$SERVER_PID" 2>/dev/null; then
    echo "服务提前退出（端口 $PORT 可能已被占用）：" >&2
    cat "$WORK/server.log" >&2
    exit 1
  fi
  # 端口上应答的得是自己的服务：先核对监听者，再看 /api/health
  if server_listens && curl -fsS -o /dev/null "http://127.0.0.1:$PORT/api/health" 2>/dev/null; then
    ready=1
    break
  fi
  sleep 0.5
done
if (( ready != 1 )); then
  echo "60 秒内端口 $PORT 上没有等到自己的服务应答 /api/health：" >&2
  cat "$WORK/server.log" >&2
  exit 1
fi

echo "FIXTURE_URL=http://127.0.0.1:$PORT"
echo "FIXTURE_REC_LOG=$WORK/rec.log"
echo "FIXTURE_WORK=$WORK"

# 等服务退出（或收到 INT/TERM，由 trap 清理）
wait "$SERVER_PID"
