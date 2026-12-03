#!/usr/bin/env bash
# 用法：tools/ci-fails.sh <PR号|run号>
#
# 列出最近一次 CI 运行里失败的任务，逐个取它自己的日志（分片一结束就能取，运行没结束也照取）。
# 去掉颜色码和时间戳后打印：Playwright 失败用例和第一段报错、unittest 的 FAIL/ERROR 块全文、
# vitest 的失败文件与断言、日志末 30 行。完整日志写到临时目录，路径打在输出里。（#1796）
#
# 参数先按 PR 号解释；不是 PR 号时当作 run 号。
set -u

REPO=ng-technology-llc/OrcBoard
WORKFLOW=CI
ESC=$'\033'
SUMMARY_LINES=120

if [ "$#" -ne 1 ] || [ -z "$1" ]; then
  echo "用法：$0 <PR号|run号>" >&2
  exit 2
fi
arg=$1

# 只留摘要用到的行：颜色码、GitHub 行首时间戳去掉，回车去掉。
clean() {
  tr -d '\r' < "$1" | sed -E "s/${ESC}\[[0-9;?]*[A-Za-z]//g; s/^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+Z //"
}

# 摘要：Playwright 失败用例（标题 + 第一段报错，遇代码框或附件停）、unittest 的 FAIL/ERROR 块（到下一条 ==== 分隔线）、
# vitest 的 FAIL 行与紧跟的断言、两家的汇总行。
summarize() {
  awk '
    function trim(s) { gsub(/^ +| +$/, "", s); return s }
    /^ +[0-9]+\) \[/ { pw = 1; pwn = 0; ut = 0; vt = 0; print "  " trim($0); next }
    /^(FAIL|ERROR): / { pw = 0; vt = 0; ut = 1; utn = 0; print; next }
    /^ +FAIL  / { pw = 0; ut = 0; vt = 3; print "  " trim($0); next }
    pw == 1 {
      t = trim($0)
      if (t ~ /^[0-9]+ (passed|failed|flaky|skipped)/) { pw = 0; print "  " t; next }
      if (t ~ /^>? *[0-9]+ \|/ || t ~ /^attachment #/) { pw = 0; next }
      if (t != "" && pwn < 8) { print "    " t; pwn++ }
      next
    }
    ut == 1 && /^={5,}$/ { ut = 0; next }
    ut == 1 && /^(Ran [0-9]+ tests?|FAILED( |$)|OK( |$))/ { ut = 0; print; next }
    ut == 1 {
      utn++
      if (utn <= 80) print
      else if (utn == 81) print "  …（块超过 80 行，已截；全文见下方日志）"
      next
    }
    /^Ran [0-9]+ tests?/ || /^(FAILED|OK)( |$)/ { print; next }
    vt > 0 {
      t = trim($0)
      if (t ~ /^❯ /) { vt = 0; print "    " t; next }
      if (t != "") { print "    " t; vt-- }
      next
    }
    /^ +Test Files +[0-9]+ failed/ || /^ +Tests +[0-9]+ failed/ { print "  " trim($0) }
  ' "$1"
}

# PR 号先查分支；查不到就当作 run 号。
if br=$(gh pr view "$arg" -R "$REPO" --json headRefName --jq .headRefName 2>/dev/null </dev/null) && [ -n "$br" ]; then
  run=$(gh run list -R "$REPO" --branch "$br" --workflow "$WORKFLOW" --limit 1 \
    --json databaseId --jq '.[0].databaseId' </dev/null) || run=""
else
  run=$arg
fi
if [ -z "$run" ] || [ "$run" = null ]; then
  echo "找不到 $arg 对应的 CI 运行" >&2
  exit 1
fi

state=$(gh run view "$run" -R "$REPO" --json status,conclusion \
  --jq '.status + " " + (.conclusion // "")' </dev/null) || {
  echo "取运行 $run 的状态失败" >&2
  exit 1
}
echo "$arg 对应运行 $run：$state"

jobs=$(gh run view "$run" -R "$REPO" --json jobs \
  --jq '.jobs[] | select(.conclusion == "failure") | "\(.databaseId)\t\(.name)"' </dev/null) || {
  echo "取运行 $run 的任务列表失败" >&2
  exit 1
}
if [ -z "$jobs" ]; then
  echo "没有失败的任务"
  exit 0
fi

base=${TMPDIR:-/tmp}
D=$(mktemp -d "${base%/}/ci-fails.XXXXXX") || exit 1
echo "日志目录：$D"

printf '%s\n' "$jobs" | while IFS=$'\t' read -r job name; do
  [ -n "$job" ] || continue
  echo ""
  echo "== 任务 $name（job $job）"
  raw="$D/job-$job.raw"
  log="$D/job-$job.log"
  if ! gh api --allow-escape-sequences "repos/$REPO/actions/jobs/$job/logs" </dev/null > "$raw" 2> "$raw.err"; then
    echo "  取日志失败：$(head -c 200 "$raw.err")"
    continue
  fi
  clean "$raw" > "$log"
  summarize "$log" > "$log.sum"
  n=$(wc -l < "$log.sum" | tr -d ' ')
  head -n "$SUMMARY_LINES" "$log.sum"
  if [ "$n" -gt "$SUMMARY_LINES" ]; then
    echo "  （摘要共 $n 行，已截到 $SUMMARY_LINES 行）"
  fi
  echo "  日志末 30 行："
  tail -n 30 "$log" | sed 's/^/    /'
  echo "  完整日志：$log"
done
