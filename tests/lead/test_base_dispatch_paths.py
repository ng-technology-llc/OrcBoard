"""派工里主路以外的六条路的对外行为（#143）。

`roles.py` 里起 AI、答弹窗、发话、按键、读屏的调用接下来要换成底座的终端口子（#146、#148）。`test_base_dispatch.py`
只护着主路；这里把另外六条路在换之前钉住：

1. agy 走换号启动器时，起 AI 之前先在新窗格里跑一行，定义一个 `agy` 函数；
2. Claude Code 对 `--add-dir` 传进去的目录单独问一次信任，派工按「下移、回车」答；
3. 给现成窗格派工、没给 `--cwd` 时，答目录信任框之前先读窗格的目录；
4. 起 AI 失败时，`failed:` 那一行带着 herdr 的错误码（接力靠它认出「工人没起来」）；
5. codex 起来以后先弹「hooks 要审」的框，派工按 `esc` 关掉再发任务书；
6. `relay-restart` 重启一个因为工人卡住而叫醒领队的接力时，给那个工人补发一句裁定。

只经命令进（`tests.support.run`），断言只看退出码、标准输出和标准错误的整行或固定开头、假 herdr 的读出函数。屏幕文字
照 `roles.py` 里认它的那个函数由程序拼，目录、名字、任务书都是编的。

失败信息会进公开的检查日志：带临时目录的比较先算成真假再断言，配固定的说明文字。
"""

import json
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tests.lead.test_base_dispatch import (
    BRIEF,
    EMPTY_INPUT,
    ISSUE,
    TRUST_DIALOG,
    WORKER,
    base_env,
    make_github,
    make_project,
    make_roles,
    make_world,
)
from tests.support import clock
from tests.support import fake_herdr as fh
from tests.support import run

SCRIPTS = run.CHECKOUT / "skills" / "lead" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import roles  # noqa: E402  只读常量 BLOCKED_RULING_PROMPT，不调函数

RELAY_TAB = "orc-q7"

# 加目录框：标题、目录、信任问题、两个选项，光标在 `No, exit` 上（照 `find_add_dir_dialog`）。
def add_dir_dialog(directory):
    return (
        "Adding a new directory:\n"
        f"{directory}\n"
        "\n"
        "This session hasn't worked here before. Is this a directory you created or one you trust?\n"
        "\n"
        "❯ No, exit\n"
        "  Yes, add it\n"
    )


# codex 的 hooks 框（标题是 `Hooks need review` 的那一种，照 `find_codex_hooks_review`）。
CODEX_HOOKS_SCREEN = (
    "Hooks need review\n"
    "\n"
    "1 hook from this project has not been trusted yet.\n"
    "\n"
    "> Continue without trusting (hooks won't run)\n"
    "\n"
    "esc skip\n"
)
# codex 的空输入框（照 `find_codex_input_box`：一行以 `›` 和空白开头，后面有字）。
CODEX_INPUT_SCREEN = "\n› Ask Codex to do anything\n"


# 三个等框的上限（roles.py 里按真实时钟算截止时间，默认 2、10、5 秒）压到 1 秒，放宽时跟着 clock.SCALE 变大、
# 不低于 1 秒：用例断言按键的次数和先后，上限不能短到慢机器上框还没换就超时。
DIALOG_WAIT = str(max(1.0, 1.0 * clock.SCALE))


def first_line_starting(text, prefix):
    """`text` 里第一行以 `prefix` 开头的行，没有时是 None。"""
    return next((line for line in text.splitlines() if line.startswith(prefix)), None)


class _PathsBase(unittest.TestCase):
    """每条用例一套：临时项目和工作树、角色表、假 herdr、假 GitHub、环境。"""

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="base-dispatch-paths-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = make_project(self.tmp)
        self.worktree = self.tmp / "wt-7"
        self.coord = self.project / ".scratch" / "coord"
        self.table = make_roles(self.tmp)
        self.herdr = make_world(self.tmp)
        self.github = make_github(self.tmp)
        codex_home = self.tmp / "codex-home"
        codex_home.mkdir()
        self.env = {
            **base_env(self.tmp),
            "LEAD_STARTUP_DIALOG_POLL_SECONDS": DIALOG_WAIT,
            "LEAD_CODEX_HOOKS_OPENING_SECONDS": DIALOG_WAIT,
            "LEAD_CODEX_HOOKS_CLOSE_SECONDS": DIALOG_WAIT,
            "CODEX_HOME": str(codex_home),
        }

    def use_agent(self, agent):
        """角色表里加一个 agent `v`，只让 implement 用它（领队照旧用 `w`：领队只许 claude 或 codex）。"""
        table = json.loads(self.table.read_text(encoding="utf-8"))
        table["agents"]["v"] = agent
        table["roles"]["implement"]["use"] = "v"
        self.table.write_text(json.dumps(table, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def dispatch_new_tab(self, path_first=()):
        return run.lead(
            "roles.py", "dispatch", "implement", "--new-tab", "--prefix", "orc", "--cwd", str(self.worktree),
            "--issue", ISSUE, "--prompt", BRIEF, "--coord-dir", str(self.coord), "--gate-passed",
            cwd=self.project, env=self.env, path_first=path_first,
        )

    def new_pane(self, done):
        """标准输出里 `tab: <标签页> pane: <窗格>` 那一行的窗格。"""
        line = first_line_starting(done.out, "tab: ")
        self.assertIsNotNone(line, done.out)
        return line.split(" pane: ", 1)[1]

    def tab_ids(self):
        return {tab["tab_id"] for tab in fh.tabs(self.herdr)}

    def assert_closed_new_tab(self, before):
        """这次开的标签页（不在 `before` 里的那个）在 `closed()` 里，现有的标签页回到 `before`。"""
        closed_tabs = [r["tab"] for r in fh.closed(self.herdr) if r["what"] == "tab"]
        self.assertEqual(len(closed_tabs), 1, closed_tabs)
        self.assertNotIn(closed_tabs[0], before)
        self.assertEqual(self.tab_ids(), before)

    def starts_working_on_prompt(self, who=WORKER):
        fh.add_reaction(self.herdr, on="prompt", who=who, then=[{"status": "working"}])


# ---------------------------------------------------------------------------------------------- 第 1 组


class AgySwapLauncherCase(_PathsBase):
    """第 1 组：agy 走换号启动器时，起 AI 之前先在新窗格里跑一行定义 `agy` 函数。"""

    def setUp(self):
        super().setUp()
        self.use_agent({"kind": "agy", "args": [], "family": "google", "launcher": "agy-swap-run"})
        self.starts_working_on_prompt()

    def test_agy_swap_launcher_defines_agy_in_the_new_pane_before_start(self):
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "agy-swap"
        # 读账号时（`list --cached --json`）报错退出：派工就按账本判，不靠它的输出。
        stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        stub.chmod(0o755)

        done = self.dispatch_new_tab(path_first=[bin_dir])

        self.assertEqual(done.code, 0, done.out + done.err)
        pane = self.new_pane(done)
        commands = fh.commands_run(self.herdr, pane)
        expected = f'unalias agy 2>/dev/null; function agy {{ {shlex.quote(str(stub))} run -- "$@"; }}'
        self.assertEqual(len(commands), 1, "新窗格里跑过的命令行不是恰好一条")
        self.assertTrue(commands[0] == expected, "新窗格里跑的不是定义 agy 函数、指向桩的那一行")
        agent = fh.load(self.herdr)["machines"][""]["agents"][pane]
        self.assertEqual((agent["name"], agent["kind"]), (WORKER, "agy"))
        self.assertEqual(fh.received(self.herdr, WORKER), [BRIEF])

    def test_agy_swap_missing_starts_plain_agy_with_a_warning(self):
        self.assertIsNone(shutil.which("agy-swap", path=run.fake_env()["PATH"]), "子进程的 PATH 上本来就有 agy-swap")

        done = self.dispatch_new_tab()

        self.assertEqual(done.code, 0, done.out + done.err)
        pane = self.new_pane(done)
        self.assertEqual(fh.commands_run(self.herdr, pane), [])
        agent = fh.load(self.herdr)["machines"][""]["agents"][pane]
        self.assertEqual((agent["name"], agent["kind"]), (WORKER, "agy"))
        self.assertEqual(fh.received(self.herdr, WORKER), [BRIEF])
        self.assertIsNotNone(first_line_starting(done.err, "warn: 没找到 agy-swap"), done.err)


# ---------------------------------------------------------------------------------------------- 第 2 组


class AddDirDialogCase(_PathsBase):
    """第 2 组：`--add-dir` 传进去的目录弹出的信任框，只答这次传进去的那个目录。"""

    def setUp(self):
        super().setUp()
        self.added = self.tmp / "added-a"
        self.added.mkdir()
        self.other = self.tmp / "other-b"
        self.other.mkdir()
        self.use_agent({"kind": "claude", "args": ["--add-dir", str(self.added)], "family": "anthropic"})
        self.starts_working_on_prompt()

    def add_dir_dialog_on_start(self, directory):
        fh.add_failure(self.herdr, command="agent start", who=WORKER, code="agent_not_ready", apply=True)
        fh.add_reaction(self.herdr, on="start", who=WORKER, then=[{"screen": add_dir_dialog(directory)}])
        fh.add_reaction(self.herdr, on="send-keys", who=WORKER, key="enter", then=[{"screen": EMPTY_INPUT}])

    def test_add_dir_dialog_for_the_added_directory_is_answered_down_enter(self):
        self.add_dir_dialog_on_start(self.added)

        done = self.dispatch_new_tab()

        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(fh.keys(self.herdr, WORKER), ["down", "enter"])
        self.assertEqual(fh.received(self.herdr, WORKER), [BRIEF])

    def test_add_dir_dialog_for_another_directory_is_not_answered(self):
        self.add_dir_dialog_on_start(self.other)
        before = self.tab_ids()

        done = self.dispatch_new_tab()

        self.assertEqual(done.code, 4, done.out + done.err)
        failed = first_line_starting(done.out, "failed: ")
        self.assertIsNotNone(failed, done.out)
        self.assertTrue("Adding a new directory:" in failed, "failed: 那一行没带加目录框的标题")
        self.assertTrue(str(self.other) in failed, "failed: 那一行没带框里写的目录")
        self.assertEqual(fh.keys(self.herdr, WORKER), [])
        self.assertEqual(fh.received(self.herdr, WORKER), [])
        self.assert_closed_new_tab(before)


# ---------------------------------------------------------------------------------------------- 第 3 组


class ExistingPaneTrustCase(_PathsBase):
    """第 3 组：给现成窗格派工、不带 `--cwd` 时，按窗格的目录判断能不能答目录信任框。"""

    PANE = "w1:p2"

    def put_pane(self, cwd):
        fh.add_tab(self.herdr, "w1:t2", ws="w1", label=WORKER)
        fh.add_pane(self.herdr, self.PANE, tab="w1:t2", cwd=cwd)
        # 和 test_base_dispatch.py 的 trust_dialog_on_start 一样：报 agent_not_ready、屏幕是信任框、回车后是空输入框。
        fh.add_failure(self.herdr, command="agent start", who=WORKER, code="agent_not_ready", apply=True)
        fh.add_reaction(self.herdr, on="start", who=WORKER, then=[{"screen": TRUST_DIALOG}])
        fh.add_reaction(self.herdr, on="send-keys", who=WORKER, key="enter", then=[{"screen": EMPTY_INPUT}])
        self.starts_working_on_prompt()

    def dispatch_existing_pane(self):
        return run.lead(
            "roles.py", "dispatch", "implement", "--name", WORKER, "--pane", self.PANE, "--issue", ISSUE,
            "--prompt", BRIEF, "--coord-dir", str(self.coord), "--gate-passed",
            cwd=self.project, env=self.env,
        )

    def test_trust_dialog_in_a_worktree_pane_is_answered_by_the_pane_cwd(self):
        self.put_pane(self.worktree)

        done = self.dispatch_existing_pane()

        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(fh.keys(self.herdr, WORKER), ["enter"])
        self.assertEqual(fh.received(self.herdr, WORKER), [BRIEF])

    def test_trust_dialog_in_a_plain_directory_pane_is_not_answered(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        self.put_pane(plain)

        done = self.dispatch_existing_pane()

        self.assertEqual(done.code, 4, done.out + done.err)
        self.assertIsNotNone(first_line_starting(done.out, "failed: agent_not_ready"), done.out)
        self.assertEqual(fh.keys(self.herdr, WORKER), [])
        self.assertEqual(fh.received(self.herdr, WORKER), [])


# ---------------------------------------------------------------------------------------------- 第 4 组


class StartFailureCodeCase(_PathsBase):
    """第 4 组：起不来时 `failed:` 那一行带 herdr 的错误码，新开的标签页收掉。"""

    def test_name_taken_failure_line_carries_the_code(self):
        fh.add_failure(self.herdr, command="agent start", who=WORKER, code="agent_name_taken")
        before = self.tab_ids()

        done = self.dispatch_new_tab()

        self.assertEqual(done.code, 4, done.out + done.err)
        failed = first_line_starting(done.out, "failed:")
        self.assertIsNotNone(failed, done.out)
        self.assertIn("agent_name_taken", failed)
        self.assert_closed_new_tab(before)
        self.assertEqual(fh.received(self.herdr, WORKER), [])

    def test_not_ready_without_a_known_dialog_fails_with_the_code(self):
        fh.add_failure(self.herdr, command="agent start", who=WORKER, code="agent_not_ready", apply=True)
        before = self.tab_ids()

        done = self.dispatch_new_tab()

        self.assertEqual(done.code, 4, done.out + done.err)
        self.assertIsNotNone(first_line_starting(done.out, "failed: agent_not_ready"), done.out)
        self.assert_closed_new_tab(before)
        self.assertEqual(fh.keys(self.herdr, WORKER), [])
        self.assertEqual(fh.received(self.herdr, WORKER), [])


# ---------------------------------------------------------------------------------------------- 第 5 组


class CodexHooksReviewCase(_PathsBase):
    """第 5 组：codex 起来先弹 hooks 框，派工按 `esc` 关掉再发任务书；关不掉就收窗口。"""

    def setUp(self):
        super().setUp()
        self.use_agent({"kind": "codex", "args": ["-m", "m-test"], "family": "openai"})
        fh.add_reaction(self.herdr, on="start", who=WORKER, then=[{"screen": CODEX_HOOKS_SCREEN}])
        self.starts_working_on_prompt()

    def test_hooks_dialog_is_closed_with_one_esc_before_the_brief(self):
        fh.add_reaction(self.herdr, on="send-keys", who=WORKER, key="esc", then=[{"screen": CODEX_INPUT_SCREEN}])

        done = self.dispatch_new_tab()

        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(fh.keys(self.herdr, WORKER), ["esc"])
        self.assertEqual(fh.received(self.herdr, WORKER), [BRIEF])

    def test_hooks_dialog_that_stays_fails_after_two_escs(self):
        before = self.tab_ids()

        done = self.dispatch_new_tab()

        self.assertEqual(done.code, 4, done.out + done.err)
        self.assertEqual(fh.keys(self.herdr, WORKER), ["esc", "esc"])
        # `failed:` 之后还有一行 hooks 的提示（`notice: codex-hooks-need-review …`），所以按 `failed:` 开头取。
        failed = [line for line in done.out.splitlines() if line.startswith("failed:")]
        self.assertEqual(failed, ["failed: codex hooks need review; esc did not close the dialog"])
        self.assert_closed_new_tab(before)
        self.assertEqual(fh.received(self.herdr, WORKER), [])


# ---------------------------------------------------------------------------------------------- 第 6 组


class RelayRestartPromptsBlockedWorkerCase(_PathsBase):
    """第 6 组：`relay-restart` 重启因工人卡住而叫醒领队的接力时，给那个工人补发一句裁定。"""

    OLD_TAB = "w1:t3"

    def setUp(self):
        super().setUp()
        worktree_root = self.tmp / "worktrees"
        worktree_root.mkdir()
        fh.add_tab(self.herdr, self.OLD_TAB, ws="w1", label=RELAY_TAB)
        fh.add_pane(self.herdr, "w1:p3", tab=self.OLD_TAB, cwd=self.project)
        # 卡住的工人：假世界里一个窗格上有 AI，名字带接力的前缀。
        fh.add_tab(self.herdr, "w1:t4", ws="w1", label=WORKER)
        fh.add_pane(self.herdr, "w1:p4", tab="w1:t4", cwd=self.worktree)
        fh.add_agent(self.herdr, "w1:p4", name=WORKER)
        # 一个已经结束的进程号：接力没在跑。
        finished = subprocess.Popen([sys.executable, "-c", "pass"])
        finished.wait(timeout=30)
        state = {
            "pid": finished.pid,
            "step": "woken",
            "woken_from": "waiting_implementer",
            "stage_times": {"events": [{"event": "wake", "reason": "blocked"}]},
            "workers": {"implement": {"name": WORKER}},
            "wake_comment_at": {"implement": "2026-12-01T10:00:00Z"},
            "launch_args": [
                "--issue", ISSUE, "--prefix", "orc", "--repo", str(self.project), "--target", "dev",
                "--worktree-root", str(worktree_root), "--risk", "normal",
            ],
        }
        (self.coord / f"relay-{ISSUE}.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

    def restart(self, *extra):
        return run.lead("roles.py", "relay-restart", "--prefix", "orc", "--issue", ISSUE, *extra,
                        cwd=self.project, env=self.env)

    def test_restart_prompts_the_blocked_worker_once(self):
        done = self.restart()

        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(fh.received(self.herdr, WORKER), [roles.BLOCKED_RULING_PROMPT])

    def test_restart_reports_a_worker_it_could_not_prompt(self):
        fh.add_failure(self.herdr, command="agent prompt", who=WORKER, code="agent_not_found")

        done = self.restart()

        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertIsNotNone(first_line_starting(done.out, f"worker-not-prompted: {WORKER} "), done.out)

    def test_restart_with_no_prompt_worker_leaves_the_worker_alone(self):
        done = self.restart("--no-prompt-worker")

        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(fh.received(self.herdr, WORKER), [])


if __name__ == "__main__":
    unittest.main()
