#!/bin/sh
# 本机用和 CI 同版本的 Playwright 官方 Linux 镜像跑 ui/ 的 e2e（#1286）。
# 用来复现「只在 CI 的 Linux WebKit 上红、本机 macOS 上绿」的问题。
#
# 用法：
#   tools/pw-linux.sh [--like-ci] [参数…]
#   参数原样交给 npx playwright test；没写 --project 时默认 --project=webkit-390。
#   例：tools/pw-linux.sh src/screens/workbench/lowheight.e2e.ts（文件路径相对 ui/，和 npx playwright test 一样）
#
# --like-ci（#1408）：按 CI 测试机的规格限容器的 CPU 和内存，免得本机快、CI 慢的毛病复现不出来。
#   规格取 CI 的基线配置，数值见下面的 cpus 和 limits。
#   本机 Docker 虚拟机的核数不够基线配置时（docker 会拒绝 --cpus 超过它），--cpus 按虚拟机核数设，并在 stderr 写明。
#   只写 --like-ci 才加限制，不写就不限。这个开关不传给 playwright。
#
# chrome 项目（#1408）：和 CI（ci.yml 第 4 步）一样，用 Playwright 自带的 Chromium，容器里设 CHROME_PATH 指向它。
#   容器里没有 Google Chrome，不设的话 chrome 项目会去找系统 Chrome 而失败。
#
# 镜像版本从 ui/package.json 的 @playwright/test 读，不写死。
# 容器里的 ui/node_modules 是卷，不用本机的（macOS 装的原生包进不了 Linux）。
# 整次 docker run 经 tools/checkq.sh 排队，和其他重检查一样记账。
set -eu

root=$(git rev-parse --show-toplevel)
cd "$root"

if ! command -v docker >/dev/null 2>&1; then
  echo "pw-linux.sh: 需要 docker（本机没找到）" >&2
  exit 1
fi

ver=$(python3 -c '
import json
d = json.load(open("ui/package.json", encoding="utf-8"))
v = (d.get("devDependencies") or {}).get("@playwright/test") or (d.get("dependencies") or {}).get("@playwright/test") or ""
print(v.lstrip("^~"))
')
case "$ver" in
  [0-9]*.[0-9]*.[0-9]*) ;;
  *)
    echo "pw-linux.sh: ui/package.json 里 @playwright/test 版本不是精确版本号：'$ver'" >&2
    exit 1
    ;;
esac

image="mcr.microsoft.com/playwright:v${ver}-noble"
lock=$(python3 -c 'import hashlib; print(hashlib.sha256(open("ui/package-lock.json", "rb").read()).hexdigest()[:16])')
volume="orcboard-pw-nm-${ver}-${lock}"

# 去掉 --like-ci（不管写在哪），其余参数顺序不变。
like_ci=0
n=$#
i=0
while [ "$i" -lt "$n" ]; do
  a=$1
  shift
  i=$((i + 1))
  if [ "$a" = --like-ci ]; then
    like_ci=1
    continue
  fi
  set -- "$@" "$a"
done

limits=""
if [ "$like_ci" = 1 ]; then
  cpus=6
  ncpu=$(docker info --format '{{.NCPU}}' 2>/dev/null || true)
  case "$ncpu" in
    ''|*[!0-9]*) ncpu=0 ;;
  esac
  if [ "$ncpu" -gt 0 ] && [ "$ncpu" -lt "$cpus" ]; then
    echo "pw-linux.sh: 本机 Docker 虚拟机只有 ${ncpu} 个 CPU，比 CI 的基线配置少 $((cpus - ncpu)) 个，--like-ci 的 --cpus 只能设到 ${ncpu}（这里复现不了全部）。" >&2
    cpus=${ncpu}
  fi
  limits="--cpus=$cpus --memory=8g"
fi

has_project=0
for a in "$@"; do
  case "$a" in
    --project|--project=*) has_project=1 ;;
  esac
done
if [ "$has_project" = 0 ]; then
  set -- --project=webkit-390 "$@"
fi

# 容器里：第一次（卷里没有标记）按锁文件装依赖；然后跑 playwright；
# 退出时把 /work 下 root 属主的条目改回本机用户（不进 node_modules 卷），免得本机之后删不掉。
inner='
set -u
restore_owner() {
  find /work -path /work/ui/node_modules -prune -o -user 0 \
    -exec chown -h "$HOST_UID:$HOST_GID" {} + 2>/dev/null ||
    echo "pw-linux.sh: 改回文件属主失败，工作目录里可能留有 root 属主的文件" >&2
}
trap restore_owner EXIT
cd /work/ui || exit 1
if [ ! -f package-lock.json ]; then
  echo "pw-linux.sh: 容器里看不到 ui/package-lock.json。仓库得放在 Docker 共享的路径下（colima 默认只共享 /Users）。" >&2
  exit 1
fi
if [ ! -f node_modules/.pw-linux-ok ]; then
  npm ci --no-audit --no-fund || exit 1
  touch node_modules/.pw-linux-ok
fi
npx playwright install chromium || exit 1
CHROME_PATH=$(node -e "console.log(require(\"@playwright/test\").chromium.executablePath())") || exit 1
export CHROME_PATH
npx playwright test "$@"
status=$?
exit $status
'

exec "$root/tools/checkq.sh" docker run --rm --ipc=host $limits \
  -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" \
  -v "$root:/work" \
  -v "$volume:/work/ui/node_modules" \
  -w /work \
  "$image" \
  sh -c "$inner" pw-linux "$@"
