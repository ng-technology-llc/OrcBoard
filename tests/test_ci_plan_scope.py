"""PR 分流规则测试（#118）：改了领队和看板共用的测试工具或底座时，`tools/ci-plan.mjs` 返回 `python.scope = all`。

调用仓库根下真实的 `node tools/ci-plan.mjs --files-stdin --get python.scope`，只清理钩子与全量开关环境变量。
"""

import json
import os
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TIMEOUT = 60

# 钩子里 git 会设的变量，以及会把 mode 改成 full 的 CI 变量：都不带进子进程。
STRIPPED_ENV_VARS = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_PREFIX",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "BASE_REF",
    "HEAD_REF",
    "FULL",
    "REF_NAME",
)


def clean_env():
    """去掉钩子与全量开关变量的环境，事件固定为 pull_request。"""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in STRIPPED_ENV_VARS and not key.startswith("GIT_CONFIG")
    }
    env["EVENT"] = "pull_request"
    return env


def plan_get(files, key):
    """按 pull_request 事件把改动文件清单喂给 tools/ci-plan.mjs，返回 `--get <key>` 打出的文本。"""
    res = subprocess.run(
        ["node", "tools/ci-plan.mjs", "--files-stdin", "--get", key],
        input="\n".join(files) + "\n",
        cwd=ROOT,
        env=clean_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=TIMEOUT,
    )
    if res.returncode != 0:
        raise AssertionError(
            f"tools/ci-plan.mjs 失败（退出码 {res.returncode}）\n"
            f"输入：{files}\n标准输出：\n{res.stdout}\n标准错误：\n{res.stderr}"
        )
    return res.stdout.strip()


def plan_python_scope(files):
    """这批改动的 python.scope。"""
    return plan_get(files, "python.scope")


# 夹具世界 tests/fixtures/e2e/ 在不在会改变 idle 的结论，这里直接调 planChecks 并固定按「在」算。
IDLE_SCRIPT = """
import { planChecks } from "./tools/ci-plan.mjs";
const changed = JSON.parse(process.argv[1]);
console.log(JSON.stringify(planChecks({ event: "pull_request", changed, fixtureWorld: true }).idle.run));
"""


def plan_idle_run(files):
    """夹具世界在时，这批改动跑不跑 idle。"""
    res = subprocess.run(
        ["node", "--input-type=module", "-e", IDLE_SCRIPT, json.dumps(files)],
        cwd=ROOT,
        env=clean_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=TIMEOUT,
    )
    if res.returncode != 0:
        raise AssertionError(f"planChecks 失败（退出码 {res.returncode}）\n输入：{files}\n标准错误：\n{res.stderr}")
    return json.loads(res.stdout)


class CiPlanPythonScopeTest(unittest.TestCase):
    """验收：共用测试工具和底座的 PR 分流结果，以及普通测试、纯领队与混合改动的对照。"""

    def assert_scope(self, files, expected):
        actual = plan_python_scope(files)
        self.assertEqual(
            actual,
            expected,
            f"改动 {files} 期望 python.scope={expected!r}，实际为 {actual!r}",
        )

    def test_shared_support_file_returns_all(self):
        """改了 tests/support/ 下的共用假程序：`python.scope` 为 all。"""
        self.assert_scope(["tests/support/fake_herdr.py"], "all")

    def test_shared_tests_init_returns_all(self):
        """改了共用的 tests/__init__.py：`python.scope` 为 all。"""
        self.assert_scope(["tests/__init__.py"], "all")

    def test_shared_tests_underscore_file_returns_all(self):
        """改了共用的 tests/_isolation.py：`python.scope` 为 all。"""
        self.assert_scope(["tests/_isolation.py"], "all")

    def test_shared_orc_file_returns_all(self):
        """改了底座 orc/ 下的文件：`python.scope` 为 all。"""
        self.assert_scope(["orc/base/github.py"], "all")

    def test_regular_test_file_returns_without_lead(self):
        """改了普通根下测试 tests/test_agents_md.py：`python.scope` 仍是 without-lead（防写得太宽）。"""
        self.assert_scope(["tests/test_agents_md.py"], "without-lead")

    def test_lead_only_file_returns_lead(self):
        """只改领队脚本 skills/lead/scripts/relay.py：`python.scope` 仍是 lead。"""
        self.assert_scope(["skills/lead/scripts/relay.py"], "lead")

    def test_lead_and_shared_support_files_return_all(self):
        """领队脚本和共用测试工具一起改：`python.scope` 为 all。"""
        self.assert_scope(["skills/lead/scripts/relay.py", "tests/support/run.py"], "all")


LEAD_SCRIPT = "skills/lead/scripts/relay.py"
LEAD_BASELINE = "tools/layers_baseline/skills/lead/scripts/relay.py.txt"


class CiPlanLeadSlowTest(unittest.TestCase):
    """验收（#207）：领队分层基线算领队的文件；整组 tests/lead 只在改动全是名单里的流程说明时不跑。"""

    def assert_plan(self, files, scope, lead_slow):
        python = json.loads(plan_get(files, "python"))
        actual = (python.get("scope"), python.get("leadSlow"))
        self.assertEqual(actual, (scope, lead_slow), f"改动 {files} 的 (python.scope, python.leadSlow) 不对")

    def test_lead_script_with_its_baseline_stays_lead(self):
        """领队脚本带着它的分层基线一起改：仍是 lead，整组照跑。"""
        self.assert_plan([LEAD_SCRIPT, LEAD_BASELINE], "lead", True)

    def test_lead_baseline_alone_is_lead(self):
        """只改领队的分层基线：lead，整组照跑。"""
        self.assert_plan([LEAD_BASELINE], "lead", True)

    def test_baseline_never_turns_a_non_lead_change_into_lead(self):
        """基线和看板源码一起改是 all；看板自己的基线不算领队的。"""
        self.assert_plan(["server.py", LEAD_BASELINE], "all", True)
        self.assert_plan(["tools/layers_baseline/domain/lead.py.txt"], "without-lead", False)

    def test_each_listed_process_doc_skips_the_lead_group(self):
        """名单里的七份流程说明，单独改任何一份都不跑整组。"""
        for path in (
            "skills/lead/MANUAL-RELAY.md",
            "skills/lead/REQUESTS.md",
            "skills/lead/briefs/plan.md",
            "skills/lead/briefs/plan-review.md",
            "skills/lead/briefs/research.md",
            "skills/lead/briefs/prod-evidence.md",
            "skills/lead/briefs/merge-main.md",
        ):
            with self.subTest(path):
                self.assert_plan([path], "lead", False)
        self.assert_plan(["skills/lead/briefs/plan.md", "skills/lead/REQUESTS.md"], "lead", False)

    def test_docs_read_by_lead_tests_and_new_docs_keep_the_lead_group(self):
        """有测试读它的文档、领队契约拷贝、名单以外新增的文档：整组照跑。"""
        for path in (
            "skills/lead/TALK.md",
            "skills/lead/SKILL.md",
            "skills/lead/PLAN.md",
            "skills/lead/WAKE.md",
            "skills/lead/DISPATCH.md",
            "skills/lead/DELIVERY.md",
            "skills/lead/TEST-RULES.md",
            "skills/lead/AUDIT.md",
            "skills/lead/briefs/test-writer.md",
            "skills/lead/briefs/implement.md",
            "skills/lead/briefs/fixer.md",
            "skills/lead/briefs/review.md",
            "skills/lead/contract/docs/contract/lead-board.md",
            "skills/lead/NEW-DOC.md",
        ):
            with self.subTest(path):
                self.assert_plan([path], "lead", True)

    def test_listed_doc_with_anything_else_keeps_the_lead_group(self):
        """名单里的文档和脚本、基线或名单外的文档一起改：整组照跑。"""
        for other in (LEAD_SCRIPT, LEAD_BASELINE, "skills/lead/TALK.md"):
            with self.subTest(other):
                self.assert_plan(["skills/lead/briefs/plan.md", other], "lead", True)

    def test_baseline_text_files_are_not_treated_as_docs_by_idle(self):
        """分层基线是 .txt，但不是文档：纯改看板的基线仍跑 idle；纯改文档照旧不跑。"""
        self.assertIs(plan_idle_run(["tools/layers_baseline/domain/lead.py.txt"]), True)
        self.assertIs(plan_idle_run(["docs/setup.md"]), False)


if __name__ == "__main__":
    unittest.main()
