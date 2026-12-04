"""手工重跑 `rerun.py` 在只读实例上不重跑（#163）。

`rerun.py` 自己拼的 gh 改经底座的 `github.call` 起以后，底座先过只读开关：设了 `ORCBOARD_READONLY=1`
的实例上，`gh run rerun` 这一条写被拒掉，脚本走「重跑失败」那一支，打一行「拒绝：…没有重跑。」、退出 1、
不记账。今天这六条直接起子进程，不经只读开关，只读实例照样发出重跑。

夹具借 `tests/lead/test_base_github_rerun.py`：导模块、不导类名，免得加载器把 `RerunCase` 也收进这个
文件、原有 6 条又跑一遍。子类里把原有用例置空，只跑这里新写的一条。假 GitHub、运行 11、协作目录都在
`RerunCase.setUp` 里备好，仓库名、单子、提交、日志都是编的。

只断言标准输出的最后一行和以「拒绝：」开头的行数：底座拒绝之前会先往标准输出打一行带时间的
`readonly: refused gh run`，读合并请求改动那一步被拒时还会多一行 `readonly: refused gh pr`。
"""

import unittest

from tests.lead import test_base_github_rerun as base
from tests.support.run import lead


class ReadonlyRerunCase(base.RerunCase):
    # 原有 6 条在 test_base_github_rerun.py 里跑，这里不再跑一遍。
    test_1_reruns_only_the_failed_jobs_and_records_it = None
    test_2_refuses_when_the_commit_used_its_rerun = None
    test_3_failed_rerun_is_not_recorded = None
    test_4_every_gh_call_goes_through_the_shim = None
    test_5_real_guard_lets_the_rerun_through = None
    test_6_without_the_shim_the_stand_in_is_not_called = None

    def test_readonly_refuses_the_rerun(self):
        """只读实例不重跑：`gh run rerun` 经底座被只读开关拒掉，打一行拒绝、退出 1、不记账、假 GitHub 没收到重跑。"""
        done = lead("rerun.py", base.RUN, "--issue", "7", cwd=self.work,
                    env={"HOME": str(self.home), "ORCBOARD_READONLY": "1"})
        self.assertEqual(done.code, 1, done.out + done.err)
        lines = done.out.splitlines()
        self.assertTrue(lines, done.out + done.err)
        last = lines[-1]
        self.assertTrue(last.startswith("拒绝：gh run rerun 失败（"), last)
        self.assertIn("readonly", last)
        self.assertTrue(last.endswith("没有重跑。"), last)
        self.assertEqual(len([line for line in lines if line.startswith("拒绝：")]), 1, done.out)
        self.assertEqual([argv for argv in self.gh_calls() if argv[:2] == ["run", "rerun"]], [])
        self.assertEqual(self.run_11()["attempt"], 1)
        self.assertFalse(self.ledger.exists())


if __name__ == "__main__":
    unittest.main()
