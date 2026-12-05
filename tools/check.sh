#!/bin/sh
# Runs the unit tests and checks the syntax of the page's inline script.
set -e
cd "$(git rev-parse --show-toplevel)"
# Git hooks export repository overrides that would corrupt repositories created by tests.
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_PREFIX GIT_COMMON_DIR GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES
# 与本机提交检查共用的环境开关（#1797）
. tools/check-env.sh

# Python 任务的逐条结果（#2056），ci.yml 的 test 任务把它传成 reports-python。上一次留下的旧文件不能带进这一次，所以一开始就删。
PY_RESULTS="ui/.reports/python.json"
rm -f "$PY_RESULTS"

npm_ci_retry() {
  for attempt in 1 2 3; do
    if npm ci; then
      return 0
    fi
    if [ "$attempt" -eq 3 ]; then
      echo "check.sh: npm ci failed after 3 attempts" >&2
      return 1
    fi
    echo "check.sh: npm ci failed (attempt $attempt), retrying in 5s..." >&2
    sleep 5
  done
}

# Determine diff base and changed files
CHANGED_FILES=""
IS_PR=""
if [ "$GITHUB_EVENT_NAME" = "pull_request" ] || [ "$EVENT" = "pull_request" ]; then
  IS_PR="yes"
fi

RUN_ALL=""
CI_EVENT="${GITHUB_EVENT_NAME:-$EVENT}"
if [ -n "$CI_EVENT" ] && [ "$CI_EVENT" != "pull_request" ]; then
  RUN_ALL="yes"
fi

if [ "$FULL" = "true" ] || [ "$FULL" = "1" ] || { [ "$HEAD_REF" = "dev" ] && [ "$BASE_REF" = "main" ]; } || { [ "$HEAD_REF" = "release" ] && [ "$BASE_REF" = "main" ]; } || { [ -n "$HEAD_REF" ] && [ -n "$BASE_REF" ] && echo "$HEAD_REF" | grep -q 'dev' && echo "$BASE_REF" | grep -q 'main'; }; then
  RUN_ALL="yes"
fi

if [ -n "$IS_PR" ]; then
  PARENTS=$(git rev-list --parents -n 1 HEAD 2>/dev/null | cut -d' ' -f2- || true)
  PARENT_COUNT=$(echo "$PARENTS" | wc -w | tr -d ' ')
  if [ "$PARENT_COUNT" = "2" ]; then
    BASE_SHA=$(echo "$PARENTS" | awk '{print $1}')
  elif [ -n "$BASE_REF" ]; then
    BASE_SHA=$(git merge-base HEAD "origin/$BASE_REF" 2>/dev/null || true)
  fi
  if [ -z "$BASE_SHA" ]; then
    BASE_SHA=$(git merge-base HEAD origin/dev 2>/dev/null || git merge-base HEAD origin/main 2>/dev/null || echo "HEAD~1")
  fi
  CHANGED_FILES=$(git diff --name-only "$BASE_SHA" HEAD 2>/dev/null || true)
elif [ -z "$RUN_ALL" ]; then
  # Local execution: diff against origin/dev, origin/main, or main
  DIFF_BASE=""
  if git rev-parse --verify origin/dev >/dev/null 2>&1; then
    DIFF_BASE="origin/dev"
  elif git rev-parse --verify origin/main >/dev/null 2>&1; then
    DIFF_BASE="origin/main"
  elif git rev-parse --verify main >/dev/null 2>&1; then
    DIFF_BASE="main"
  fi
  if [ -n "$DIFF_BASE" ]; then
    BASE_SHA=$(git merge-base HEAD "$DIFF_BASE" 2>/dev/null || true)
    if [ -n "$BASE_SHA" ]; then
      CHANGED_FILES=$(git diff --name-only "$BASE_SHA" 2>/dev/null || true)
    fi
  fi
fi

ONLY_ACCEPTANCE=""
TOUCHES_UI=""
TOUCHES_BACKEND=""

if [ -n "$CHANGED_FILES" ] && [ -z "$RUN_ALL" ]; then
  NON_ACCEPTANCE=$(echo "$CHANGED_FILES" | grep -v '^ui/acceptance/' || true)
  if [ -z "$NON_ACCEPTANCE" ]; then
    ONLY_ACCEPTANCE="yes"
  fi
  UI_CHANGES=$(echo "$CHANGED_FILES" | grep '^ui/' || true)
  if [ -n "$UI_CHANGES" ]; then
    TOUCHES_UI="yes"
  fi
  BACKEND_CHANGES=$(echo "$CHANGED_FILES" | grep -E '(\.py$|^docs/contract/)' || true)
  if [ -n "$BACKEND_CHANGES" ]; then
    TOUCHES_BACKEND="yes"
  fi
fi

# 跳过 Python 的判断只有一处：tools/ci-plan.mjs（#1141、#1158）。改动全在 ui/ 下、
# 又没碰 tests/ 会读到的 ui/ 路径，才跳过；其余一律 Python 全量。没有 node 或取不到结果时不敢跳过。
# scope 决定跑哪一组 Python 测试（#1359）：lead 只跑领队那组，without-lead 不带 tests/lead，all 两组都跑。
PY_SCOPE="all"
# 整组 tests/lead 这次跑不跑（计划的 python.leadSlow）；只有计划明说 false 才当不跑。
PY_LEAD_SLOW="true"
if [ -z "$RUN_ALL" ] && [ -n "$CHANGED_FILES" ] && [ "$SKIP_PYTHON_UNITTEST" != "yes" ]; then
  PY_NEEDED=$(printf '%s\n' "$CHANGED_FILES" | EVENT=pull_request node tools/ci-plan.mjs --files-stdin --get python.run 2>/dev/null || echo true)
  if [ "$PY_NEEDED" = "false" ]; then
    SKIP_PYTHON_UNITTEST="yes"
    PY_SKIP_NOTE="本 PR 没改 Python，跳过"
  else
    PY_SCOPE=$(printf '%s\n' "$CHANGED_FILES" | EVENT=pull_request node tools/ci-plan.mjs --files-stdin --get python.scope 2>/dev/null || echo all)
    if [ "$PY_SCOPE" != "none" ]; then
      PY_LEAD_SLOW=$(printf '%s\n' "$CHANGED_FILES" | EVENT=pull_request node tools/ci-plan.mjs --files-stdin --get python.leadSlow 2>/dev/null || echo true)
      [ "$PY_LEAD_SLOW" = "false" ] || PY_LEAD_SLOW="true"
    fi
  fi
fi

if [ -f "ui/package.json" ]; then
  if [ -n "$RUN_ALL" ] || [ -n "$TOUCHES_UI" ]; then
    echo "check.sh: running ui npm run check..."
    (cd ui && npm_ci_retry && npm run check)
  elif [ -n "$TOUCHES_BACKEND" ] && [ "$PY_SCOPE" != "lead" ]; then
    # 4. 改了后台 .py 或 docs/contract/ 的 PR：ui/scripts/gen-types.mjs 存在时另跑生成类型和 tsc
    if [ -f "ui/scripts/gen-types.mjs" ]; then
      echo "check.sh: backend changed, running ui gen-types and tsc..."
      (cd ui && [ -d "node_modules" ] || npm_ci_retry; node scripts/gen-types.mjs && npx tsc --noEmit)
    else
      echo "check.sh: ui/scripts/gen-types.mjs not found, skipping ui typegen"
    fi
  else
    echo "check.sh: no ui changes, skipping ui checks"
  fi
else
  echo "check.sh: ui/package.json not found, skipping ui checks"
fi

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
    echo "check.sh: Python 3.11+ required (found $CURRENT_VER). Please run with Python 3.11+." >&2
    exit 1
  fi
fi

# 改既有测试不许放宽（#1626）：只在 PR 上跑，比上面算好的 BASE_SHA 和 HEAD。
# main、dev、ui-a 的 push、定时检查、手动整套都不跑。
if [ -n "$IS_PR" ] && [ -f "tools/check_test_diff.py" ]; then
  "$PYTHON" -I tools/check_test_diff.py --base "$BASE_SHA"
fi

# 接口清单与领队契约拷贝比对：放在所有提前结束之前，只改验收场景或领队技能的 PR 也跑到。
if [ -f "docs/contract/schemas/endpoints/_collect.py" ]; then
  "$PYTHON" -I docs/contract/schemas/endpoints/_collect.py --check
fi
if [ -f "tools/lead_contract_copy.py" ]; then
  "$PYTHON" -I tools/lead_contract_copy.py --check
fi
if [ -f "tools/check_test_timing.py" ]; then
  "$PYTHON" -I tools/check_test_timing.py
fi

SKIP_PYTHON_UNITTEST="${SKIP_PYTHON_UNITTEST:-}"
if [ "${SKIP_PYTHON_TESTS:-}" = "1" ] || [ "$SKIP_PYTHON_UNITTEST" = "1" ] || [ "$SKIP_PYTHON_UNITTEST" = "yes" ]; then
  SKIP_PYTHON_UNITTEST="yes"
fi

# ui/acceptance/scenes/ 会被 tests/ 读到，所以只改 ui/acceptance/ 的 PR 也要等计划说可以跳过 Python 才提前结束。
if [ "$ONLY_ACCEPTANCE" = "yes" ] && [ "$SKIP_PYTHON_UNITTEST" = "yes" ]; then
  if [ -f "tools/check_copy.py" ]; then
    "$PYTHON" -I tools/check_copy.py
  fi
  echo "check.sh: PR only modified ui/acceptance/, path checks passed."
  exit 0
fi

TEST_HOME=""
if [ "$SKIP_PYTHON_UNITTEST" = "yes" ]; then
  echo "check.sh: ${PY_SKIP_NOTE:-跳过 Python unittest（SKIP_PYTHON_UNITTEST）}"
else
  "$PYTHON" -I - <<'EOF'
import ast
import sys
from pathlib import Path

bad_prefixes = (".scratch", "/Users/")
violations = []

for path in sorted(Path("tests").rglob("*.py")):
    if "__pycache__" in path.parts:
        continue
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError) as exc:
        sys.stderr.write(f"check.sh: {path}: {exc}\n")
        raise SystemExit(1)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if name not in {"Path", "open"} or not node.args:
            continue
        arg = node.args[0]
        if (
            isinstance(arg, ast.Constant)
            and isinstance(arg.value, str)
            and arg.value.startswith(bad_prefixes)
        ):
            violations.append((path, node.lineno, arg.value))

if violations:
    sys.stderr.write("check.sh: tests read uncommitted local paths:\n")
    for path, lineno, value in violations:
        sys.stderr.write(f"  {path}:{lineno}: {value!r}\n")
    sys.stderr.write("测试只能读 `tests/fixtures/` 下已提交的文件\n")
    raise SystemExit(1)
EOF

  TMP_BASE="${TMPDIR:-/tmp}"
  TEST_HOME=$(mktemp -d "${TMP_BASE%/}/orcboard-tests.XXXXXX")
  trap '[ -n "$TEST_HOME" ] && rm -rf "$TEST_HOME"' EXIT HUP INT TERM
  CHECKQ=""
  if [ -f "tools/checkq.sh" ]; then
    CHECKQ="tools/checkq.sh"
  fi
  # 跑 unittest 并把每条用例的结果写进 ui/.reports/python.json（#2056）：
  # {"tests": [{"id": "<TestCase.id()>", "status": "passed" 或别的}]}。只有真过了才是 passed；
  # 失败、出错、子测试失败、跳过、预期失败、意外成功都不是。有用例没过时照旧非零退出，文件照样写。
  # 同一次 check.sh 里分几次跑（lead 范围）时，后一次并进前一次的结果。
  # 调 Python 的形状仍是 `python -m unittest …`（tests/test_ci_plan*.py 靠它认出跑了哪一组）：
  # 记录器作为 sitecustomize 放在临时目录、经 PYTHONPATH 加载，只对这一条 -m unittest 进程生效。
  PY_HOOK_DIR="$TEST_HOME/py-hook"
  mkdir -p "$PY_HOOK_DIR"
  cat > "$PY_HOOK_DIR/sitecustomize.py" <<'PYEOF'
import os
import sys

OUT = os.environ.get("PY_RESULTS_FILE")
if OUT and list(getattr(sys, "orig_argv", [])[1:3]) == ["-m", "unittest"]:
    # 只认这一个进程：取走环境变量，测试里再起的子进程继承不到。
    del os.environ["PY_RESULTS_FILE"]
    import json
    import unittest

    class RecordingResult(unittest.TextTestResult):
        statuses = {}

        def startTest(self, test):
            self.statuses.setdefault(test.id(), "passed")
            super().startTest(test)

        def _mark(self, test, status):
            if self.statuses.get(test.id(), "passed") == "passed":
                self.statuses[test.id()] = status

        def addFailure(self, test, err):
            self._mark(test, "failed")
            super().addFailure(test, err)

        def addError(self, test, err):
            self._mark(test, "error")
            super().addError(test, err)

        def addSkip(self, test, reason):
            self._mark(test, "skipped")
            super().addSkip(test, reason)

        def addExpectedFailure(self, test, err):
            self._mark(test, "expected_failure")
            super().addExpectedFailure(test, err)

        def addUnexpectedSuccess(self, test):
            self._mark(test, "unexpected_success")
            super().addUnexpectedSuccess(test)

        def addSubTest(self, test, subtest, err):
            if err is not None:
                self._mark(test, "failed" if issubclass(err[0], test.failureException) else "error")
            super().addSubTest(test, subtest, err)

    _plain_run = unittest.TextTestRunner.run

    def _recording_run(self, test):
        RecordingResult.statuses = {}
        try:
            return _plain_run(self, test)
        finally:
            merged = {}
            try:
                with open(OUT, encoding="utf-8") as fh:
                    for entry in json.load(fh)["tests"]:
                        merged[entry["id"]] = entry["status"]
            except (OSError, ValueError, KeyError, TypeError):
                pass
            merged.update(RecordingResult.statuses)
            os.makedirs(os.path.dirname(OUT), exist_ok=True)
            tmp = OUT + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump({"tests": [{"id": k, "status": v} for k, v in sorted(merged.items())]}, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, OUT)

    unittest.TextTestRunner.resultclass = RecordingResult
    unittest.TextTestRunner.run = _recording_run
PYEOF
  run_py_tests() {
    $CHECKQ env \
      HOME="$TEST_HOME" \
      ORCBOARD_TEST_HOME="$TEST_HOME" \
      ORCBOARD_STATE="$TEST_HOME/.local/state/orcboard/state.json" \
      PY_RESULTS_FILE="$PWD/$PY_RESULTS" \
      PYTHONPATH="$PY_HOOK_DIR${PYTHONPATH:+:$PYTHONPATH}" \
      "$PYTHON" -m unittest "$@"
  }
  run_py_shards() {
    $CHECKQ env \
      HOME="$TEST_HOME" \
      ORCBOARD_TEST_HOME="$TEST_HOME" \
      ORCBOARD_STATE="$TEST_HOME/.local/state/orcboard/state.json" \
      PY_RESULTS_FILE="$PWD/$PY_RESULTS" \
      "$PYTHON" tools/run_py_shards.py "$@"
  }
  count_py_tests() {
    [ -d "$1" ] || { echo 0; return; }
    find "$1" \( -name __pycache__ -o -path "${2:-}" \) -prune -o -name 'test*.py' ! -type d -print | wc -l | tr -d ' '
  }
  case "$PY_SCOPE" in
    lead)
      # 只改了领队技能（#1359）：领队那组（tests/lead）加上根下的领队与合约测试。
      # CI 的 test 任务设了 LEAD_GROUP_SKIP=1（#1472），整组交给 lead-slow 任务，这里不再跑（空发现会以 5 退出）。
      if lead_group_skipped; then
        :
      elif has_py_tests tests/lead; then
        if [ -f "tools/run_py_shards.py" ] && [ "$(count_py_tests tests/lead)" -gt 1 ]; then
          run_py_shards discover -s tests/lead -t . -q
        else
          run_py_tests discover -s tests/lead -t . -q
        fi
      else
        echo "check.sh: tests/lead 没有测试，跳过"
      fi
      LEAD_MODULES=""
      LEAD_COUNT=0
      for f in tests/test_lead_import.py tests/test_contract_*.py tests/test_cleanup_sandbox*.py; do
        [ -f "$f" ] || continue
        LEAD_MODULES="$LEAD_MODULES tests.$(basename "$f" .py)"
        LEAD_COUNT=$((LEAD_COUNT + 1))
      done
      # 整组交给 lead-slow、而它这次又不跑时（只改了名单里的流程说明），扫全仓 .md 的这一份在这里跑。
      if lead_group_skipped && [ "$PY_LEAD_SLOW" = "false" ] && [ -f tests/lead/test_lead_test_rules.py ]; then
        LEAD_MODULES="$LEAD_MODULES tests.lead.test_lead_test_rules"
        LEAD_COUNT=$((LEAD_COUNT + 1))
      fi
      # 清单为空时不能跑：不带模块的 python -m unittest 会自己去发现测试（#2825）。
      if [ -n "$LEAD_MODULES" ]; then
        if [ -f "tools/run_py_shards.py" ] && [ "$LEAD_COUNT" -gt 1 ]; then
          run_py_shards -t . $LEAD_MODULES -q
        else
          run_py_tests $LEAD_MODULES -q
        fi
      else
        echo "check.sh: tests/ 根下的领队与合约组没有测试，跳过"
      fi
      ;;
    without-lead)
      # 不带 tests/lead（#1359）：它只在改了领队的文件、改了合约、dev／main 的整套时才跑。
      # 根下的测试是 tests/ 下 test*.py 这几个模块（tests/lead 是子包，discover 才会进去）。
      NO_LEAD_MODULES=""
      NO_LEAD_COUNT=0
      for f in tests/test*.py; do
        [ -f "$f" ] || continue
        NO_LEAD_MODULES="$NO_LEAD_MODULES tests.$(basename "$f" .py)"
        NO_LEAD_COUNT=$((NO_LEAD_COUNT + 1))
      done
      if [ -n "$NO_LEAD_MODULES" ]; then
        if [ -f "tools/run_py_shards.py" ] && [ "$NO_LEAD_COUNT" -gt 1 ]; then
          run_py_shards -t . $NO_LEAD_MODULES -q
        else
          run_py_tests $NO_LEAD_MODULES -q
        fi
      else
        echo "check.sh: tests/ 根下没有测试，跳过"
      fi
      ;;
    *)
      # 整套（dev、main 的 push，合约改动，或 CI 之外的本机跑）：和原来一样经由 checkq 启动。
      # 设了 LEAD_GROUP_SKIP 时 tests/lead 整组不收，只有它有测试就等于没有测试（#2825）。
      NOT_COLLECTED=""
      if lead_group_skipped; then
        NOT_COLLECTED="tests/lead"
      fi
      if has_py_tests tests "$NOT_COLLECTED"; then
        if [ -f "tools/run_py_shards.py" ] && [ "$(count_py_tests tests "$NOT_COLLECTED")" -gt 1 ]; then
          run_py_shards discover -s tests -t . -q
        else
          run_py_tests discover -s tests -t . -q
        fi
      else
        echo "check.sh: tests/ 没有测试，跳过"
      fi
      ;;
  esac
fi

if [ -f "tools/check_layers.py" ]; then
  "$PYTHON" -I tools/check_layers.py
fi

if [ "$PY_SCOPE" = "lead" ] && [ "$SKIP_PYTHON_UNITTEST" != "yes" ]; then
  # 只改了领队技能：到这里为止，只剩 check_copy（#1359）。
  if [ -f "tools/check_copy.py" ]; then
    "$PYTHON" -I tools/check_copy.py
  fi
  echo "check.sh: 只改了领队技能，只跑领队测试和 check_copy。"
  exit 0
fi

if [ -f "tools/check_patch_targets.py" ]; then
  "$PYTHON" -I tools/check_patch_targets.py
fi

if [ -f "tools/check_move.py" ] && [ -d "tools/move_allow" ]; then
  DIFF_BASE="origin/main"
  if ! git rev-parse --verify origin/main >/dev/null 2>&1; then
    DIFF_BASE="main"
  fi
  new_allows=$(git diff --name-only --diff-filter=A "$DIFF_BASE"...HEAD -- tools/move_allow/ 2>/dev/null || true)
  for allow_file in $new_allows; do
    if [ -f "$allow_file" ]; then
      header=$(grep -m 1 '^# base ' "$allow_file" || true)
      base_sha=$(echo "$header" | awk '{print $3}')
      files=$(echo "$header" | sed -n 's/.*files //p')
      if [ -n "$base_sha" ] && [ -n "$files" ]; then
        "$PYTHON" -I tools/check_move.py --base "$base_sha" --files $files --allow "$allow_file"
      fi
    fi
  done
fi

if [ -f "tools/contract_check.py" ]; then "$PYTHON" -I tools/contract_check.py --self-test; fi
# 性能预算量的是夹具世界，夹具不在就没有可量的（#2825）。
if [ -f "tools/perf_budget.py" ] && [ -f "tests/fixtures/board_world.py" ]; then
  "$PYTHON" -I tools/perf_budget.py
fi
if [ -f "tools/check_copy.py" ]; then
  "$PYTHON" -I tools/check_copy.py
fi
# 跳过的用例在 CI 上不运行，等于没测：ui/ 下不许出现 test.fixme（#1175）
if [ -f "tools/check_fixme.py" ]; then
  "$PYTHON" -I tools/check_fixme.py
fi
# 后台 Python 的 ruff 检查：只查会出错的规则，只拦新增（#1415）。ruff 版本见 tools/check_ruff.py 的 RUFF_VERSION。
if [ -f "tools/check_ruff.py" ]; then
  "$PYTHON" -I tools/check_ruff.py
fi

