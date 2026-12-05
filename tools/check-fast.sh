#!/bin/sh
# 快速提交前检查：只跑受本次改动影响的测试和始终要跑的快检。
# 整套 tools/check.sh 仍然在 CI 上对每个 PR、每次合入各跑一次。
#
# 用法：
#   tools/check-fast.sh                  提交前（读暂存区改动）
#   tools/check-fast.sh <from>..<to>     检查指定提交范围
set -e
cd "$(git rev-parse --show-toplevel)"
# Git hooks export repository overrides that would corrupt repositories created by tests.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_PREFIX GIT_COMMON_DIR GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES
# 与 CI 检查共用的环境开关（#1797）：LEAD_GROUP_SKIP 等，见 tools/check-env.sh
. tools/check-env.sh

PYTHON="${PYTHON:-python3}"
if ! "$PYTHON" -c 'import tomllib' >/dev/null 2>&1; then
  FOUND=""
  for p in /opt/homebrew/bin/python3 /usr/local/bin/python3; do
    if [ -x "$p" ] && "$p" -c 'import tomllib' >/dev/null 2>&1; then
      PYTHON="$p"
      FOUND="yes"
      break
    fi
  done
  if [ -z "$FOUND" ]; then
    CURRENT_VER="$("$PYTHON" --version 2>&1 || echo 'unknown')"
    echo "check-fast.sh: Python 3.11+ required (found $CURRENT_VER). Please run with Python 3.11+." >&2
    exit 1
  fi
fi

# 领队技能（#1359）：改了 skills/lead/、tests/lead/ 或两组共用的 tests/support/、tests/__init__.py、tests/_*.py 时，跑对应的领队测试（这几处是两组共用的）。
# skills/lead/scripts/<x>.py 对到 tests/lead/test_lead_<x>.py；tests/support/* 按 AST 传递引用只跑相关测试；对不上的及 skills/lead/、tests/lead/*、tests/__init__.py、tests/_*.py 跑整个 tests/lead。
# 快检的选择器（check_fast_runner.py）只认 tests/test_*.py，这组由这里补上；整套仍在 CI 上跑。
if [ -n "$1" ]; then
  LEAD_FILES=$(git diff --name-only --no-renames "${1%%..*}" "${1#*..}" 2>/dev/null || true)
else
  LEAD_FILES=$({ git diff --name-only --no-renames --cached; git diff --name-only --no-renames HEAD; } 2>/dev/null || true)
fi
LEAD_TESTS=""
LEAD_WHOLE=""
SUPPORT_FILES=""
NL='
'
add_lead_test() {
  case " $LEAD_TESTS " in
    *" $1 "*) ;;
    *) LEAD_TESTS="$LEAD_TESTS $1" ;;
  esac
}
while IFS= read -r f; do
  [ -n "$f" ] || continue
  case "$f" in
    skills/lead/scripts/*.py)
      stem=$(basename "$f" .py)
      if [ -f "tests/lead/test_lead_$stem.py" ]; then
        add_lead_test "tests/lead/test_lead_$stem.py"
      else
        LEAD_WHOLE=yes
      fi
      ;;
    tests/lead/test_*.py)
      if [ -f "$f" ]; then add_lead_test "$f"; fi
      ;;
    tests/__init__.py|tests/_*.py)
      LEAD_WHOLE=yes
      ;;
    tests/support/*)
      SUPPORT_FILES="${SUPPORT_FILES}${SUPPORT_FILES:+$NL}$f"
      ;;
    skills/lead/*|tests/lead/*)
      LEAD_WHOLE=yes
      ;;
  esac
done <<EOF
$LEAD_FILES
EOF

if [ -n "$SUPPORT_FILES" ] && [ -z "$LEAD_WHOLE" ]; then
  TEST_DEPS="$(dirname "$0")/test_deps.py"
  if [ -f "$TEST_DEPS" ]; then
    OLD_IFS="$IFS"
    IFS="$NL"
    set -f
    SUPPORT_DEPS=$("$PYTHON" -I "$TEST_DEPS" --group lead --root . $SUPPORT_FILES) || SUPPORT_DEPS="__FALLBACK__"
    set +f
    IFS="$OLD_IFS"
    while IFS= read -r dep; do
      [ -n "$dep" ] || continue
      if [ "$dep" = "__FALLBACK__" ]; then
        LEAD_WHOLE=yes
      elif [ -f "$dep" ]; then
        add_lead_test "$dep"
      fi
    done <<EOF
$SUPPORT_DEPS
EOF
  else
    LEAD_WHOLE=yes
  fi
fi

RC=0
"$PYTHON" -I "$(dirname "$0")/check_fast_runner.py" "$@" || RC=$?

LEAD_RC=0
if [ -n "$LEAD_WHOLE$LEAD_TESTS" ] && lead_group_skipped; then
  # 与 check.sh 一致（#1797）：设了开关就整组不跑，空发现不算失败。
  echo "check-fast: LEAD_GROUP_SKIP=1，跳过领队测试（tests/lead）；整组由 CI 的 lead-slow 任务跑。"
elif [ -n "$LEAD_WHOLE$LEAD_TESTS" ] && ! has_py_tests tests/lead; then
  echo "check-fast: tests/lead 没有测试，跳过"
elif [ -n "$LEAD_WHOLE$LEAD_TESTS" ]; then
  if [ -n "$LEAD_WHOLE" ]; then
    LEAD_ARGS="discover -s tests/lead -t ."
    LEAD_COUNT=$(find tests/lead -name __pycache__ -prune -o -name 'test*.py' ! -type d -print | wc -l | tr -d ' ')
  else
    LEAD_ARGS=""
    LEAD_COUNT=0
    for t in $LEAD_TESTS; do
      LEAD_ARGS="$LEAD_ARGS tests.lead.$(basename "$t" .py)"
      LEAD_COUNT=$((LEAD_COUNT + 1))
    done
  fi
  echo "check-fast: 跑领队测试（tests/lead）..."
  TEST_HOME=$(mktemp -d "${TMPDIR:-/tmp}/orcboard-tests.XXXXXX")
  CHECKQ=""
  if [ -f "tools/checkq.sh" ]; then
    CHECKQ="tools/checkq.sh"
  fi
  if [ -f "tools/run_py_shards.py" ] && [ "$LEAD_COUNT" -gt 1 ]; then
    if [ -n "$LEAD_WHOLE" ]; then
      SHARD_ARGS="$LEAD_ARGS -q"
    else
      SHARD_ARGS="-t . $LEAD_ARGS -q"
    fi
    $CHECKQ env \
      HOME="$TEST_HOME" \
      ORCBOARD_TEST_HOME="$TEST_HOME" \
      ORCBOARD_STATE="$TEST_HOME/.local/state/orcboard/state.json" \
      "$PYTHON" tools/run_py_shards.py $SHARD_ARGS || LEAD_RC=$?
  else
    $CHECKQ env \
      HOME="$TEST_HOME" \
      ORCBOARD_TEST_HOME="$TEST_HOME" \
      ORCBOARD_STATE="$TEST_HOME/.local/state/orcboard/state.json" \
      "$PYTHON" -m unittest $LEAD_ARGS -q || LEAD_RC=$?
  fi
  rm -rf "$TEST_HOME"
fi

if [ "$RC" -ne 0 ]; then
  exit "$RC"
fi
exit "$LEAD_RC"
