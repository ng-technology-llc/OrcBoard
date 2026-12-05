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
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.lead.test_base_dispatch import (
    BRIEF,
    EMPTY_INPUT,
    ISSUE,
    MODEL_ARGS,
    TRUST_DIALOG,
    WORKER,
    base_env,
    make_github,
    make_project,
    make_roles,
    make_world,
)
from tests.support import clock
from tests.support import fake_hc as fhc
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


class HcDispatchPathsCase(unittest.TestCase):
    """hc 端派工分支路径（#244）：agy-swap 入 argv、agy 配额先关窗再重建、早期模型错关窗、未识别弹窗关窗。"""

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="base-hc-paths-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = make_project(self.tmp)
        self.worktree = self.tmp / "wt-7"
        self.coord = self.project / ".scratch" / "coord"
        self.table = make_roles(self.tmp)
        self.hc = self.tmp / "hc" / "state.json"
        fhc.init_state(self.hc)
        fhc.add_terminal(
            self.hc,
            str(self.project),
            tid="t1",
            name="lead-orc",
            template="claude",
            status="idle",
            labels={"orc.project": "orc", "orc.managed": "1", "orc.kind": "claude", "orc.tab_label": "lead"},
        )
        fhc.install_fake_hc(self.hc)
        self.github = make_github(self.tmp)
        wait_limit = str(max(2.0, 2.0 * clock.SCALE))
        self.env = {
            "HC_TERMINAL_ID": "t1",
            "LEAD_ROLES_DEFAULT_TABLE": str(self.table),
            "LEAD_STATE_DIR": str(self.tmp / "state"),
            "LEAD_ROLES_LOCAL": str(self.tmp / "roles" / "local.json"),
            "LEAD_STARTUP_DIALOG_POLL_SECONDS": "0",
            "LEAD_WORKING_WAIT_SECONDS": wait_limit,
            "LEAD_HC_START_WAIT_SECONDS": wait_limit,
        }

    def update_roles_table(self, *, agents=None, implement=None, claude_usage_threshold=None):
        table = json.loads(self.table.read_text(encoding="utf-8"))
        if agents is not None:
            table["agents"].update(agents)
        if implement is not None:
            table["roles"]["implement"].update(implement)
        if claude_usage_threshold is not None:
            table["claude_usage_threshold"] = claude_usage_threshold
        self.table.write_text(json.dumps(table, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def dispatch_new_tab(self, path_first=()):
        return run.lead(
            "roles.py",
            "dispatch",
            "implement",
            "--new-tab",
            "--prefix",
            "orc",
            "--cwd",
            str(self.worktree),
            "--issue",
            ISSUE,
            "--prompt",
            BRIEF,
            "--coord-dir",
            str(self.coord),
            "--gate-passed",
            cwd=self.project,
            env=self.env,
            path_first=path_first,
        )

    def test_hc_agy_swap_enters_argv_and_warns_when_missing(self):
        self.update_roles_table(
            agents={"v": {"kind": "agy", "args": ["--flag"], "family": "google", "launcher": "agy-swap-run"}},
            implement={"use": "v"},
        )
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "agy-swap"
        stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        stub.chmod(0o755)
        fhc.add_reaction(self.hc, on="send", who=WORKER, then=[{"status": "working"}])

        done = self.dispatch_new_tab(path_first=[bin_dir])
        self.assertEqual(done.code, 0, done.out + done.err)
        rec = [r for r in fhc.launched(self.hc) if r.get("name") == WORKER][-1]
        self.assertEqual(rec["argv"], [os.path.abspath(stub), "run", "--", "--flag"])
        self.assertEqual(rec["labels"].get("orc.kind"), "agy")
        self.assertEqual(rec["labels"].get("orc.managed"), "1")
        self.assertEqual(fhc.received(self.hc, WORKER), [BRIEF])

        # 删掉 agy-swap 桩：打告警并退回普通 agy 启动。
        stub.unlink()
        fhc.set_labels(self.hc, WORKER, {"orc.tab_label": "old"})
        run.run(["hc", "kill", rec["tid"]], cwd=self.project, env=self.env)
        run.run(["hc", "rm", rec["tid"]], cwd=self.project, env=self.env)
        fhc.add_reaction(self.hc, on="send", who=WORKER, then=[{"status": "working"}])

        missing = self.dispatch_new_tab()
        self.assertEqual(missing.code, 0, missing.out + missing.err)
        self.assertIn("warn: 没找到 agy-swap", missing.err)
        rec2 = [r for r in fhc.launched(self.hc) if r.get("name") == WORKER][-1]
        self.assertEqual(rec2["argv"], ["agy", "--flag"])

    def test_hc_agy_startup_quota_closes_terminal_before_relaunching_fallback(self):
        self.update_roles_table(
            agents={
                "a_agy": {"kind": "agy", "args": [], "family": "google"},
                "w": {"kind": "claude", "args": list(MODEL_ARGS), "family": "anthropic"},
            },
            implement={"use": "a_agy", "fallback": ["w"]},
            claude_usage_threshold="off",
        )
        fhc.add_reaction(
            self.hc,
            on="run",
            who=WORKER,
            then=[
                {"status": "working", "screen": "Individual quota reached\nResets in 1h.\n"},
                {"status": "idle", "screen": EMPTY_INPUT},
            ],
        )
        fhc.add_reaction(self.hc, on="send", who=WORKER, then=[{"status": "working"}])

        done = self.dispatch_new_tab()
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertIn("startup quota: a_agy", done.err)
        launches = [r for r in fhc.launched(self.hc) if r.get("name") == WORKER]
        self.assertEqual(len(launches), 2)
        first_tid = launches[0]["tid"]
        self.assertEqual([k["tid"] for k in fhc.killed(self.hc)], [first_tid])
        self.assertEqual([r["tid"] for r in fhc.removed(self.hc)], [first_tid])
        self.assertEqual(launches[1]["labels"].get("orc.kind"), "claude")
        self.assertEqual(fhc.received(self.hc, WORKER), [BRIEF])

    def test_hc_model_error_and_unrecognized_blocked_close_launched_terminal(self):
        # 1) launch 后立刻以 model error 结束 -> 关闭终端并报 model error。
        fhc.add_reaction(
            self.hc,
            on="run",
            who=WORKER,
            then=[
                {"status": "done", "screen": "There's an issue with the selected model (m-test).\n"},
            ],
        )
        model_fail = self.dispatch_new_tab()
        self.assertEqual(model_fail.code, 4, model_fail.out + model_fail.err)
        self.assertIn("failed: model error There's an issue with the selected model (m-test).", model_fail.out)
        self.assertEqual(len(fhc.killed(self.hc)), 1)
        self.assertEqual(len(fhc.removed(self.hc)), 1)

        # 2) launch 后停在未识别的 blocked 弹窗 -> 关闭终端并报 agent_not_ready。
        fhc.add_reaction(
            self.hc,
            on="run",
            who=WORKER,
            then=[
                {"status": "blocked", "screen": "Unknown prompt dialog\n"},
            ],
        )
        blocked_fail = self.dispatch_new_tab()
        self.assertEqual(blocked_fail.code, 4, blocked_fail.out + blocked_fail.err)
        self.assertIn("failed: agent_not_ready", blocked_fail.out)
        self.assertEqual(len(fhc.killed(self.hc)), 2)
        self.assertEqual(len(fhc.removed(self.hc)), 2)

    def test_hc_slow_clearing_dialog_waits_for_idle_without_double_answering(self):
        fhc.add_reaction(self.hc, on="run", who=WORKER, then=[{"status": "blocked", "screen": TRUST_DIALOG}])
        fhc.add_reaction(self.hc, on="keys", who=WORKER, key="enter", then=[{}])
        fhc.add_reaction(
            self.hc,
            on="wait",
            who=WORKER,
            then=[
                {"status": "blocked", "screen": TRUST_DIALOG},
                {"status": "blocked", "screen": TRUST_DIALOG},
                {"status": "idle", "screen": EMPTY_INPUT},
            ],
        )
        fhc.add_reaction(self.hc, on="send", who=WORKER, then=[{"status": "working"}])

        done = self.dispatch_new_tab()

        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(fhc.keys(self.hc, WORKER), ["enter"])
        self.assertEqual(fhc.received(self.hc, WORKER), [BRIEF])


class StartupDialogWaitCase(unittest.TestCase):
    """答完启动弹窗后：弹窗消退慢必须接着等 idle，串联新弹窗则在 blocked 时立即处理。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-dialog-wait-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = make_project(self.tmp)
        self.added = self.tmp / "added-dir"
        self.added.mkdir()

    def test_slow_clearing_dialog_waits_for_idle_without_answering_twice(self):
        state = {"screen": TRUST_DIALOG, "status": "blocked"}
        pressed = []

        def fake_press(target, *keys):
            pressed.append(keys)

        def fake_read(target, *, source="visible", lines=None, fmt=None):
            return state["screen"]

        def fake_wait_status(target, *, until=("idle", "done", "blocked"), timeout=60):
            if "blocked" in until and state["status"] == "blocked":
                return "blocked"
            state["screen"] = EMPTY_INPUT
            state["status"] = "idle"
            return "idle"

        with mock.patch.dict(os.environ, {"LEAD_STARTUP_DIALOG_POLL_SECONDS": "0"}), \
                mock.patch.object(roles.terminal, "press", side_effect=fake_press), \
                mock.patch.object(roles.terminal, "read", side_effect=fake_read), \
                mock.patch.object(roles.terminal, "wait_status", side_effect=fake_wait_status):
            ready, pane_text, detail = roles.answer_startup_dialogs(
                WORKER,
                "t2",
                TRUST_DIALOG,
                str(self.project),
                [],
                "claude",
                [],
            )

        self.assertTrue(ready, (pane_text, detail))
        self.assertEqual(detail, "")
        self.assertEqual(pressed, [("enter",)])

    def test_chained_dialog_wakes_on_blocked_without_hitting_idle_timeout(self):
        second_dialog = add_dir_dialog(self.added)
        state = {"screen": TRUST_DIALOG, "status": "blocked", "now": 100.0}
        pressed = []

        def fake_monotonic():
            return state["now"]

        def fake_press(target, *keys):
            pressed.append(keys)
            if keys == ("enter",):
                state["screen"] = "Loading...\n"
                state["status"] = "working"
            elif keys == ("down", "enter"):
                state["screen"] = EMPTY_INPUT
                state["status"] = "idle"

        def fake_read(target, *, source="visible", lines=None, fmt=None):
            return state["screen"]

        def fake_wait_status(target, *, until=("idle", "done", "blocked"), timeout=60):
            if state["screen"] == "Loading...\n":
                state["screen"] = second_dialog
                state["status"] = "blocked"
            if state["status"] in until:
                state["now"] += 0.1
                return state["status"]
            state["now"] += timeout
            return None

        with mock.patch.dict(os.environ, {"LEAD_STARTUP_DIALOG_POLL_SECONDS": "0"}), \
                mock.patch.object(roles.time, "monotonic", side_effect=fake_monotonic), \
                mock.patch.object(roles.terminal, "press", side_effect=fake_press), \
                mock.patch.object(roles.terminal, "read", side_effect=fake_read), \
                mock.patch.object(roles.terminal, "wait_status", side_effect=fake_wait_status):
            ready, pane_text, detail = roles.answer_startup_dialogs(
                WORKER,
                "t2",
                TRUST_DIALOG,
                str(self.project),
                ["--add-dir", str(self.added)],
                "claude",
                [],
            )

        self.assertTrue(ready, (pane_text, detail))
        self.assertEqual(detail, "")
        self.assertEqual(pressed, [("enter",), ("down", "enter")])
        self.assertLess(state["now"] - 100.0, 60.0)


if __name__ == "__main__":
    unittest.main()
