"""PR 分流规则测试（#118）：改了领队和看板共用的测试工具或底座时，`tools/ci-plan.mjs` 返回 `python.scope = all`。

调用仓库根下真实的 `node tools/ci-plan.mjs --files-stdin --get python.scope`，只清理钩子与全量开关环境变量。
"""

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


def plan_python_scope(files):
    """按 pull_request 事件把改动文件清单喂给 tools/ci-plan.mjs，返回 python.scope。"""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in STRIPPED_ENV_VARS and not key.startswith("GIT_CONFIG")
    }
    env["EVENT"] = "pull_request"
    res = subprocess.run(
        ["node", "tools/ci-plan.mjs", "--files-stdin", "--get", "python.scope"],
        input="\n".join(files) + "\n",
        cwd=ROOT,
        env=env,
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


if __name__ == "__main__":
    unittest.main()
