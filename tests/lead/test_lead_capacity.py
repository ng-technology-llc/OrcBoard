"""派工余量脚本 `capacity.py` 的 `read_agents` 与 `read_github_quota` 对外行为测试（#160）。

经 `tests/support/run.py` 的 `run` 以 `python3 -I -c ... <脚本目录>` 起隔离子进程，
只从 `capacity.read_agents` 与 `capacity.read_github_quota` 两个公开入口验证行为；
假 `herdr` 与假 `gh` 使用 `tests.support.fake_herdr`、`tests.support.fake_github`。
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import fake_github as fg
from tests.support import fake_herdr as fh
from tests.support import run

SCRIPTS_DIR = run.CHECKOUT / "skills" / "lead" / "scripts"

READ_AGENTS_CODE = (
    "import json, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "import capacity\n"
    "print(json.dumps(capacity.read_agents()))\n"
)

READ_QUOTA_CODE = (
    "import json, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "import capacity\n"
    "quota, reason = capacity.read_github_quota()\n"
    "types = {k: type(v).__name__ for k, v in quota.items()} if isinstance(quota, dict) else None\n"
    'print(json.dumps({"quota": quota, "reason": reason, "types": types}))\n'
)

READ_QUOTA_TWICE_CODE = (
    "import json, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "import capacity\n"
    "first = capacity.read_github_quota()\n"
    "second = capacity.read_github_quota()\n"
    'print(json.dumps({"first": list(first), "second": list(second)}))\n'
)

READ_BOTH_CODE = (
    "import json, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "import capacity\n"
    "agents = capacity.read_agents()\n"
    "quota, reason = capacity.read_github_quota()\n"
    'print(json.dumps({"agents": agents, "quota": quota, "reason": reason}))\n'
)


def shown(done: run.Done) -> str:
    return f"\n退出码 {done.code}\n标准输出：\n{done.out}标准错误：\n{done.err}"


class CapacityTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-capacity-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cwd = self.tmp / "cwd"
        self.cwd.mkdir()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.herdr = fh.new_world(self.tmp / "herdr" / "state.json")
        fh.install_fake_herdr(self.herdr)
        self.github = fg.new_world(self.tmp / "github" / "state.json")
        fg.install_fake_gh(self.github)

    def run_capacity(self, code: str, *, scripts_dir: Path | None = None) -> run.Done:
        target = scripts_dir or SCRIPTS_DIR
        return run.run(
            [sys.executable, "-I", "-c", code, str(target)],
            cwd=self.cwd,
            env={"HOME": str(self.home)},
        )

    def add_two_agents(self) -> None:
        fh.add_workspace(self.herdr, "w1", label="orc", cwd=self.cwd)
        fh.add_tab(self.herdr, "w1:t1", ws="w1", label="orc-x101")
        fh.add_tab(self.herdr, "w1:t2", ws="w1", label="orc-x102")
        fh.add_pane(self.herdr, "w1:p1", tab="w1:t1", cwd=self.cwd)
        fh.add_pane(self.herdr, "w1:p2", tab="w1:t2", cwd=self.cwd)
        fh.add_agent(self.herdr, "w1:p1", name="orc-x101", status="working")
        fh.add_agent(self.herdr, "w1:p2", name="orc-x102", status="idle")

    def test_read_agents_lists_both_agents_from_herdr(self):
        self.add_two_agents()

        done = self.run_capacity(READ_AGENTS_CODE)

        self.assertEqual(done.code, 0, shown(done))
        self.assertEqual(done.err, "", shown(done))
        agents = json.loads(done.out)
        self.assertIsInstance(agents, list, shown(done))
        self.assertEqual(len(agents), 2, shown(done))
        self.assertTrue(all(isinstance(item, dict) for item in agents), shown(done))
        self.assertEqual({item.get("name") for item in agents}, {"orc-x101", "orc-x102"}, shown(done))

    def test_read_agents_returns_empty_list_when_no_agents_and_none_when_down(self):
        with self.subTest("没有 AI 时返回空列表"):
            done = self.run_capacity(READ_AGENTS_CODE)
            self.assertEqual(done.code, 0, shown(done))
            self.assertEqual(done.err, "", shown(done))
            self.assertEqual(json.loads(done.out), [], shown(done))

        with self.subTest("herdr 不可读时返回 null"):
            self.add_two_agents()
            fh.set_down(self.herdr)
            done = self.run_capacity(READ_AGENTS_CODE)
            self.assertEqual(done.code, 0, shown(done))
            self.assertEqual(done.err, "", shown(done))
            self.assertEqual(done.out.strip(), "null", shown(done))
            self.assertIsNone(json.loads(done.out), shown(done))

    def test_read_github_quota_returns_four_floats_and_empty_reason(self):
        fg.set_quota(self.github, "graphql", remaining=4000, limit=5000)

        done = self.run_capacity(READ_QUOTA_CODE)

        self.assertEqual(done.code, 0, shown(done))
        self.assertEqual(done.err, "", shown(done))
        payload = json.loads(done.out)
        self.assertEqual(payload["reason"], "", shown(done))
        self.assertEqual(
            payload["types"],
            {"remaining": "float", "limit": "float", "used": "float", "reset": "float"},
            shown(done),
        )
        quota = payload["quota"]
        self.assertEqual(quota["remaining"], 4000.0, shown(done))
        self.assertEqual(quota["limit"], 5000.0, shown(done))
        self.assertEqual(quota["used"], 1000.0, shown(done))
        self.assertIsInstance(quota["reset"], float, shown(done))

    def test_read_github_quota_returns_none_and_reason_when_limit_is_zero(self):
        fg.set_quota(self.github, "graphql", remaining=0, limit=0)

        done = self.run_capacity(READ_QUOTA_CODE)

        self.assertEqual(done.code, 0, shown(done))
        self.assertEqual(done.err, "", shown(done))
        payload = json.loads(done.out)
        self.assertIsNone(payload["quota"], shown(done))
        self.assertEqual(payload["reason"], "rate_limit graphql limit is zero", shown(done))

    def test_read_github_quota_reads_fresh_without_caching(self):
        fg.set_quota(self.github, "graphql", remaining=4000, limit=5000)

        done = self.run_capacity(READ_QUOTA_TWICE_CODE)

        self.assertEqual(done.code, 0, shown(done))
        self.assertEqual(done.err, "", shown(done))
        payload = json.loads(done.out)
        self.assertEqual(payload["first"][1], "", shown(done))
        self.assertEqual(payload["second"][1], "", shown(done))
        self.assertEqual(payload["first"][0]["remaining"], 4000.0, shown(done))
        self.assertEqual(payload["second"][0]["remaining"], 4000.0, shown(done))
        calls = [call["argv"] for call in fg.calls(self.github)]
        self.assertEqual(calls, [["api", "rate_limit"], ["api", "rate_limit"]], shown(done))

    def test_deployed_copy_reads_agents_and_quota_via_product_checkout(self):
        self.add_two_agents()
        fg.set_quota(self.github, "graphql", remaining=4000, limit=5000)
        deployed_scripts = self.tmp / "deployed" / "scripts"
        deployed_scripts.mkdir(parents=True)
        for name in ("capacity.py", "_product.py"):
            shutil.copy2(SCRIPTS_DIR / name, deployed_scripts / name)

        done = self.run_capacity(READ_BOTH_CODE, scripts_dir=deployed_scripts)

        self.assertEqual(done.code, 0, shown(done))
        self.assertEqual(done.err, "", shown(done))
        payload = json.loads(done.out)
        self.assertIsInstance(payload["agents"], list, shown(done))
        self.assertEqual({item.get("name") for item in payload["agents"]}, {"orc-x101", "orc-x102"}, shown(done))
        self.assertIsInstance(payload["quota"], dict, shown(done))
        self.assertEqual(payload["quota"]["remaining"], 4000.0, shown(done))
        self.assertEqual(payload["quota"]["limit"], 5000.0, shown(done))
        self.assertEqual(payload["reason"], "", shown(done))


if __name__ == "__main__":
    unittest.main()
