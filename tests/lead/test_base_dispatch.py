"""领队派一个工人（`roles.py dispatch`）的对外行为，含发文字前的拦截环境（#57）。

接下来 `roles.py` 里开标签页、起 AI、答信任弹窗、发任务书、关窗口那一套要改调底座的终端口子。这里的用例在改动前
把行为钉住：只经命令进（`tests.support.run`），断言只看退出码、标准输出的整行、假 herdr 的问行为函数、假 GitHub
的调用记录和协作目录里的文件。唯一的例外：第 1 条读 `load()` 里这个 AI 那一条，核对起的 AI 种类和参数。

失败信息会进公开的检查日志：比 `PATH`、新窗格环境、检出里的目录的断言一律先算成真假或个数再断言，配固定的说明文字，
不用会把被比较的值原样打出来的写法（`assertEqual(值, 值)`、`assertIn`、`assertNotIn`）。

下面的模块级函数是派工这一组安全网共用的夹具，#75（接力的标签页）照名字 `from tests.lead.test_base_dispatch
import …` 复用。前缀、单号、任务书、模型名都是编的。
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import fake_github as fg
from tests.support import fake_hc as fhc
from tests.support import fake_herdr as fh
from tests.support import run

SCRIPTS = run.CHECKOUT / "skills" / "lead" / "scripts"
SHIM = SCRIPTS / "shim"

WORKER = "orc-x7"
ISSUE = "7"
BRIEF = "ISSUE=#7 编的任务书：照单实现，交活前跑相关检查。"
MODEL_ARGS = ["--model", "m-test", "--effort", "low"]

# 编的信任目录弹窗：`roles.py` 认 `trust the contents of this project` 和 `Yes, I trust this folder` 这两句。
TRUST_DIALOG = (
    "Do you trust the contents of this project?\n"
    "\n"
    "Claude Code may read files in this folder.\n"
    "\n"
    " > 1. Yes, I trust this folder\n"
    "   2. No, exit\n"
)
# 答完弹窗后的空输入框。
EMPTY_INPUT = "> \n"

ROLE_LETTERS = (
    ("plan", "n"),
    ("plan-review", "p"),
    ("implement", "x"),
    ("test-writer", "t"),
    ("fixer", "f"),
    ("review", "r"),
    ("research", "s"),
    ("prod-evidence", "e"),
    ("merge-main", "m"),
)


# ---------------------------------------------------------------------------------------------- 夹具


def make_project(tmp):
    """在 `tmp` 里建项目仓库（一个提交）、工作树 `<tmp>/wt-7` 和协作目录 `<项目>/.scratch/coord/`；返回项目目录。"""
    tmp = Path(tmp)
    project = tmp / "project"
    project.mkdir()
    for argv in (
        ["git", "init", "-q", "-b", "main"],
        ["git", "commit", "-q", "--allow-empty", "-m", "start"],
        ["git", "worktree", "add", "-q", str(tmp / "wt-7")],
    ):
        done = run.run(argv, cwd=project)
        if done.code != 0:
            raise AssertionError(f"{' '.join(argv[:3])} 退出 {done.code}：{done.err}")
    (project / ".scratch" / "coord").mkdir(parents=True)
    return project


def make_roles(tmp):
    """写最小角色表 `<tmp>/roles/roles.json`，旁边 `briefs/` 放 9 份占位任务书；返回表的路径。"""
    directory = Path(tmp) / "roles"
    briefs = directory / "briefs"
    briefs.mkdir(parents=True)
    roles = {"lead": {"use": "w", "fallback": []}, "relay": {"letter": "q", "kind": "process"}}
    for role, letter in ROLE_LETTERS:
        roles[role] = {"use": "w", "fallback": [], "letter": letter}
        (briefs / f"{role}.md").write_text(f"# {role}\n\n编的占位任务书。\n", encoding="utf-8")
    table = {
        "agents": {"w": {"kind": "claude", "args": list(MODEL_ARGS), "family": "anthropic"}},
        "roles": roles,
    }
    path = directory / "roles.json"
    path.write_text(json.dumps(table, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def make_world(tmp):
    """假 herdr 世界：工作区 `w1`（目录是项目）、标签页 `w1:t1`、调用者自己的窗格 `w1:p1`；装好假 herdr，返回状态文件。

    装假程序的登记由测试类的 `setUp` 写 `self.addCleanup(run.clear_fakes)` 收。
    """
    tmp = Path(tmp)
    state = fh.new_world(tmp / "herdr")
    fh.add_workspace(state, "w1", label="orc", cwd=tmp / "project")
    fh.add_tab(state, "w1:t1", ws="w1", label="lead")
    fh.add_pane(state, "w1:p1", tab="w1:t1", cwd=tmp / "project")
    fh.install_fake_herdr(state)
    return state


def make_github(tmp):
    """假 GitHub 世界，两种额度都充足；装好假 gh，返回状态文件。"""
    state = fg.new_world(Path(tmp) / "github" / "state.json")
    fg.install_fake_gh(state)
    return state


def base_env(tmp):
    """派工命令的环境：调用者所在的工作区和窗格、角色表、这条用例自己的名额排队目录。"""
    tmp = Path(tmp)
    return {
        "HERDR_WORKSPACE_ID": "w1",
        "HERDR_PANE_ID": "w1:p1",
        "LEAD_ROLES_DEFAULT_TABLE": str(tmp / "roles" / "roles.json"),
        "LEAD_STATE_DIR": str(tmp / "state"),
    }


def dispatch_args(project, cwd):
    """派一个工人的参数（`dispatch` 之后的部分）。"""
    return [
        "dispatch", "implement", "--new-tab", "--prefix", "orc", "--cwd", str(cwd), "--issue", ISSUE,
        "--prompt", BRIEF, "--coord-dir", str(Path(project) / ".scratch" / "coord"), "--gate-passed",
    ]


# ---------------------------------------------------------------------------------------------- 用例


class _DispatchBase(unittest.TestCase):
    """每条用例一套：临时项目和工作树、角色表、假 herdr、假 GitHub、环境。"""

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="base-dispatch-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = make_project(self.tmp)
        self.worktree = self.tmp / "wt-7"
        self.coord = self.project / ".scratch" / "coord"
        make_roles(self.tmp)
        path_before = run.fake_env()["PATH"].split(os.pathsep)
        self.herdr = make_world(self.tmp)
        self.github = make_github(self.tmp)
        self.env = base_env(self.tmp)
        # 测试装的假 herdr、假 gh 所在的目录：装之后 PATH 上多出来的那几项。
        self.fake_dirs = [entry for entry in run.fake_env()["PATH"].split(os.pathsep) if entry not in path_before]

    def dispatch(self, cwd=None, path_first=()):
        cwd = self.worktree if cwd is None else cwd
        return run.lead("roles.py", *dispatch_args(self.project, cwd), cwd=self.project, env=self.env,
                        path_first=path_first)

    def tab_ids(self):
        return {tab["tab_id"] for tab in fh.tabs(self.herdr)}

    def trust_dialog_on_start(self, screen=TRUST_DIALOG):
        """`agent start` 报 `agent_not_ready`（AI 照样登记）；新窗格起来时屏幕上是信任弹窗，按 `enter` 后是空输入框。"""
        fh.add_failure(self.herdr, command="agent start", who=WORKER, code="agent_not_ready", apply=True)
        fh.add_reaction(self.herdr, on="start", who=WORKER, then=[{"screen": screen}])
        fh.add_reaction(self.herdr, on="send-keys", who=WORKER, key="enter", then=[{"screen": EMPTY_INPUT}])

    def starts_working_on_prompt(self):
        fh.add_reaction(self.herdr, on="prompt", who=WORKER, then=[{"status": "working"}])

    def assert_closed_new_tab(self, before):
        """这次开的标签页（不在 `before` 里的那个）和它的窗格都在 `closed()` 里。"""
        records = fh.closed(self.herdr)
        closed_tabs = [r["tab"] for r in records if r["what"] == "tab"]
        self.assertEqual(len(closed_tabs), 1, records)
        self.assertNotIn(closed_tabs[0], before)
        closed_panes = [r for r in records if r["what"] == "pane"]
        self.assertEqual(len(closed_panes), 1, records)
        self.assertEqual(closed_panes[0]["tab"], closed_tabs[0])
        self.assertEqual(self.tab_ids(), before)


class DispatchCase(_DispatchBase):
    """第 1–4 条：派一个工人、答不答信任弹窗、起不来时收窗口、起来了不干活。"""

    # ------------------------------------------------------------------ 第 1 条

    def test_dispatch_answers_trust_dialog_and_sends_brief(self):
        self.trust_dialog_on_start()
        self.starts_working_on_prompt()
        focused_before = fh.focused(self.herdr)

        done = self.dispatch()

        self.assertEqual(done.code, 0, done.out + done.err)
        lines = done.out.splitlines()
        self.assertGreaterEqual(len(lines), 2, done.out)
        self.assertTrue(lines[-2].startswith("tab: "), lines)
        self.assertTrue(lines[-1].startswith(f"started: name={WORKER} "), lines)
        new_pane = lines[-2].split(" pane: ", 1)[1]

        new_tabs = [tab for tab in fh.tabs(self.herdr, ws="w1") if tab["tab_id"] != "w1:t1"]
        self.assertEqual([(tab["label"], tab["cwd"]) for tab in new_tabs], [(WORKER, str(self.worktree))])

        agent = fh.load(self.herdr)["machines"][""]["agents"][new_pane]
        self.assertEqual((agent["name"], agent["kind"], agent["args"]), (WORKER, "claude", MODEL_ARGS))

        self.assertEqual(fh.keys(self.herdr, WORKER), ["enter"])
        self.assertEqual(fh.received(self.herdr, WORKER), [BRIEF])
        self.assertEqual(fh.focused(self.herdr), focused_before)
        self.assertNotEqual(fh.focused(self.herdr), new_pane)

        record = json.loads((self.coord / f"dispatch-{ISSUE}.json").read_text(encoding="utf-8"))
        self.assertEqual(record["workers"]["implement"], {"name": WORKER, "pane": new_pane})

    # ------------------------------------------------------------------ 第 2 条

    def test_dialog_outside_a_repository_is_not_answered(self):
        self.trust_dialog_on_start()
        self.starts_working_on_prompt()
        plain = self.tmp / "plain"
        plain.mkdir()
        before = self.tab_ids()

        done = self.dispatch(cwd=plain)

        self.assertEqual(done.code, 4, done.out + done.err)
        self.assertTrue(any(line.startswith("failed: agent_not_ready") for line in done.out.splitlines()), done.out)
        self.assertEqual(fh.keys(self.herdr, WORKER), [])
        self.assertEqual(fh.received(self.herdr, WORKER), [])
        self.assert_closed_new_tab(before)

    # ------------------------------------------------------------------ 第 3 条

    def test_failed_start_closes_the_new_tab(self):
        fh.add_failure(self.herdr, command="agent start", who=WORKER, code="agent_not_found")
        self.starts_working_on_prompt()
        before = self.tab_ids()

        done = self.dispatch()

        self.assertEqual(done.code, 4, done.out + done.err)
        self.assertTrue(any(line.startswith("failed: ") for line in done.out.splitlines()), done.out)
        self.assert_closed_new_tab(before)
        self.assertEqual(fh.received(self.herdr, WORKER), [])

    # ------------------------------------------------------------------ 第 4 条

    def test_agent_that_never_starts_working_fails(self):
        done = self.dispatch()

        self.assertEqual(done.code, 4, done.out + done.err)
        self.assertEqual(done.out.splitlines()[-1:], ["failed: not working"])
        # 首次发话一遍，等不到 `working` 后重发一遍：少哪一遍都不对。
        self.assertEqual(fh.received(self.herdr, WORKER), [BRIEF, BRIEF])


class PrivacyEnvCase(_DispatchBase):
    """第 5 条：拦截目录完整时，新窗格的环境带不带拦截。"""

    def test_required_puts_shim_first_and_turns_privacy_on(self):
        (self.coord / "dispatch.json").write_text('{"privacy": "required"}\n', encoding="utf-8")
        self.starts_working_on_prompt()

        done = self.dispatch(path_first=[SHIM])

        self.assertEqual(done.code, 0, done.out + done.err)
        env = fh.env_of(self.herdr, WORKER)
        self.assertEqual(env.get("LEAD_PRIVACY"), "required")
        path = env.get("PATH", "").split(os.pathsep)
        self.assertTrue(path[0] == str(SHIM), "新窗格 PATH 的第一项不是检出里的外壳目录")
        self.assertEqual(path.count(str(SHIM)), 1)
        for name in ("gh", "git"):
            self.assertTrue((SHIM / name).is_file() and os.access(SHIM / name, os.X_OK), name)

    def assert_no_guard(self, done):
        self.assertEqual(done.code, 0, done.out + done.err)
        env = fh.env_of(self.herdr, WORKER)
        self.assertFalse("LEAD_PRIVACY" in env, "不带拦截时新窗格的环境里有 LEAD_PRIVACY")
        shims = [entry for entry in env.get("PATH", "").split(os.pathsep) if entry.endswith("/shim")]
        self.assertEqual(len(shims), 0, "不带拦截时新窗格的 PATH 里有名字以 /shim 结尾的目录")

    def test_off_adds_no_guard(self):
        (self.coord / "dispatch.json").write_text('{"privacy": "off"}\n', encoding="utf-8")
        self.starts_working_on_prompt()
        self.assert_no_guard(self.dispatch())

    def test_no_dispatch_json_adds_no_guard(self):
        self.starts_working_on_prompt()
        self.assert_no_guard(self.dispatch())


class PrivacyRefusedCase(_DispatchBase):
    """第 6 条：拦截目录缺文件或 `dispatch.json` 坏掉时，一个窗口都不开、一个 AI 都不起、额度都不读。"""

    def copy_scripts(self):
        """把 `skills/lead/scripts/` 整个拷到临时目录，返回拷贝。"""
        copy = self.tmp / "copy" / "scripts"
        shutil.copytree(SCRIPTS, copy, ignore=shutil.ignore_patterns("__pycache__"))
        return copy

    def run_copy(self, copy):
        return run.run([sys.executable, copy / "roles.py", *dispatch_args(self.project, self.worktree)],
                       cwd=self.project, env=self.env)

    def assert_refused(self, done, mentions=None):
        self.assertEqual(done.code, 4, done.out + done.err)
        if mentions is not None:
            self.assertIn(mentions, done.out)
        self.assertEqual(self.tab_ids(), {"w1:t1"})
        self.assertEqual(fh.closed(self.herdr), [])
        with self.assertRaises(ValueError):
            fh.env_of(self.herdr, WORKER)  # 没有叫这个名字的 AI，也没有这个窗格
        self.assertEqual(fg.calls(self.github), [])
        both = done.out + done.err
        self.assertFalse(run.fake_env()["PATH"] in both, "标准输出或标准错误里带了子进程 PATH 的整串")
        self.assertEqual(len(self.fake_dirs), 2)
        for fake_dir in self.fake_dirs:
            self.assertFalse(fake_dir in both, "标准输出或标准错误里带了测试装的假程序目录")

    def require_privacy(self):
        (self.coord / "dispatch.json").write_text('{"privacy": "required"}\n', encoding="utf-8")

    def test_missing_gh_shim_refuses(self):
        self.require_privacy()
        copy = self.copy_scripts()
        (copy / "shim" / "gh").unlink()
        self.assert_refused(self.run_copy(copy), mentions="shim/gh")

    def test_missing_git_shim_refuses(self):
        self.require_privacy()
        copy = self.copy_scripts()
        (copy / "shim" / "git").unlink()
        self.assert_refused(self.run_copy(copy), mentions="shim/git")

    def test_shim_not_executable_refuses(self):
        self.require_privacy()
        copy = self.copy_scripts()
        (copy / "shim" / "gh").chmod(0o644)
        self.assert_refused(self.run_copy(copy), mentions="shim/gh")

    def test_dispatch_json_not_json_refuses(self):
        (self.coord / "dispatch.json").write_text("{privacy: required\n", encoding="utf-8")
        self.assert_refused(self.dispatch())

    def test_dispatch_json_unknown_privacy_refuses(self):
        (self.coord / "dispatch.json").write_text('{"privacy": "sometimes"}\n', encoding="utf-8")
        self.assert_refused(self.dispatch())


def _claude_trust_dialog(decline_line, accept_line):
    """Claude Code 目录信任弹窗：`No, exit` 紧挨在 `Yes, I trust this folder` 上面。"""
    return (
        "Accessing workspace:\n"
        "\n"
        "Quick safety check: Is this a project you created or one you trust?\n"
        "\n"
        f"{decline_line}\n"
        f"{accept_line}\n"
        "\n"
        "Enter to confirm · Esc to cancel\n"
    )


class ClaudeTrustDialogCase(_DispatchBase):
    """#110：Claude Code 目录信任框（`No, exit` 紧挨在 `Yes, I trust this folder` 上面）。"""

    def test_claude_trust_dialog_cursor_on_no_moves_down_before_enter(self):
        screen = _claude_trust_dialog("❯ No, exit", "  Yes, I trust this folder")
        self.trust_dialog_on_start(screen=screen)
        self.starts_working_on_prompt()

        done = self.dispatch()

        self.assertEqual(done.code, 0, done.out + done.err)
        lines = done.out.splitlines()
        self.assertGreaterEqual(len(lines), 1, done.out)
        self.assertTrue(lines[-1].startswith(f"started: name={WORKER} "), lines)
        self.assertEqual(fh.keys(self.herdr, WORKER), ["down", "enter"])
        self.assertEqual(fh.received(self.herdr, WORKER), [BRIEF])

    def test_claude_trust_dialog_numbered_greater_cursor_on_no_moves_down(self):
        screen = _claude_trust_dialog(" > 1. No, exit", "   2. Yes, I trust this folder")
        self.trust_dialog_on_start(screen=screen)
        self.starts_working_on_prompt()

        done = self.dispatch()

        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(fh.keys(self.herdr, WORKER), ["down", "enter"])
        self.assertEqual(fh.received(self.herdr, WORKER), [BRIEF])

    def test_claude_trust_dialog_outside_repository_is_not_answered(self):
        screen = _claude_trust_dialog("❯ No, exit", "  Yes, I trust this folder")
        self.trust_dialog_on_start(screen=screen)
        self.starts_working_on_prompt()
        plain = self.tmp / "plain"
        plain.mkdir()
        before = self.tab_ids()

        done = self.dispatch(cwd=plain)

        self.assertEqual(done.code, 4, done.out + done.err)
        self.assertTrue(
            any(line.startswith("failed: agent_not_ready") for line in done.out.splitlines()),
            done.out,
        )
        self.assertEqual(fh.keys(self.herdr, WORKER), [])
        self.assertEqual(fh.received(self.herdr, WORKER), [])
        self.assert_closed_new_tab(before)

    def test_claude_trust_dialog_cursor_on_yes_sends_only_enter(self):
        screen = _claude_trust_dialog("  No, exit", "❯ Yes, I trust this folder")
        self.trust_dialog_on_start(screen=screen)
        self.starts_working_on_prompt()

        done = self.dispatch()

        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertTrue(
            any(line.startswith(f"started: name={WORKER} ") for line in done.out.splitlines()),
            done.out,
        )
        self.assertEqual(fh.keys(self.herdr, WORKER), ["enter"])
        self.assertEqual(fh.received(self.herdr, WORKER), [BRIEF])

    def test_claude_trust_dialog_without_cursor_is_not_answered(self):
        screen = _claude_trust_dialog("  No, exit", "  Yes, I trust this folder")
        self.trust_dialog_on_start(screen=screen)
        self.starts_working_on_prompt()
        before = self.tab_ids()

        done = self.dispatch()

        self.assertEqual(done.code, 4, done.out + done.err)
        failed = [line for line in done.out.splitlines() if line.startswith("failed: ")]
        self.assertEqual(len(failed), 1, done.out)
        self.assertIn("Yes, I trust this folder", failed[0])
        self.assertEqual(fh.keys(self.herdr, WORKER), [])
        self.assertEqual(fh.received(self.herdr, WORKER), [])
        self.assert_closed_new_tab(before)

    def test_agy_trust_dialog_yes_above_no_sends_only_enter(self):
        screen = (
            "Accessing workspace:\n"
            "\n"
            "Do you trust the contents of this project?\n"
            "\n"
            "> Yes, I trust this folder\n"
            "  No, exit\n"
            "\n"
            "↑/↓ Navigate · enter Confirm\n"
        )
        self.trust_dialog_on_start(screen=screen)
        self.starts_working_on_prompt()

        done = self.dispatch()

        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(fh.keys(self.herdr, WORKER), ["enter"])
        self.assertEqual(fh.received(self.herdr, WORKER), [BRIEF])


class HcDispatchCase(unittest.TestCase):
    """hc 端派工（#244）：`--new-tab` 一步 launch 带 `orc.managed=1`/`no_parent`、答弹窗、`--resume` 仅记 `orc.session_id`、保 `--pane` 与 `missing HERDR_WORKSPACE_ID`。"""

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="base-hc-dispatch-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = make_project(self.tmp)
        self.worktree = self.tmp / "wt-7"
        self.coord = self.project / ".scratch" / "coord"
        make_roles(self.tmp)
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
        self.env = {
            "HC_TERMINAL_ID": "t1",
            "LEAD_ROLES_DEFAULT_TABLE": str(self.tmp / "roles" / "roles.json"),
            "LEAD_STATE_DIR": str(self.tmp / "state"),
            "LEAD_STARTUP_DIALOG_POLL_SECONDS": "0",
        }

    def dispatch(self, *extra, env=None, path_first=()):
        return run.lead(
            "roles.py",
            *dispatch_args(self.project, self.worktree),
            *extra,
            cwd=self.project,
            env=self.env if env is None else env,
            path_first=path_first,
        )

    def test_hc_new_tab_launches_one_step_answers_trust_dialog_and_carries_guard_env(self):
        (self.coord / "dispatch.json").write_text('{"privacy": "required"}\n', encoding="utf-8")
        fhc.add_reaction(self.hc, on="run", who=WORKER, then=[{"status": "blocked", "screen": TRUST_DIALOG}])
        fhc.add_reaction(self.hc, on="keys", who=WORKER, key="enter", then=[{"status": "idle", "screen": EMPTY_INPUT}])
        fhc.add_reaction(self.hc, on="send", who=WORKER, then=[{"status": "working"}])

        done = self.dispatch(path_first=[SHIM])

        self.assertEqual(done.code, 0, done.out + done.err)
        lines = done.out.splitlines()
        self.assertTrue(any(line.startswith("tab: ") for line in lines), lines)
        self.assertTrue(any(line.startswith(f"started: name={WORKER} ") for line in lines), lines)

        launches = [rec for rec in fhc.launched(self.hc) if rec.get("name") == WORKER]
        self.assertEqual(len(launches), 1)
        rec = launches[0]
        self.assertTrue(rec["no_parent"])
        self.assertEqual(rec["labels"].get("orc.managed"), "1")
        self.assertEqual(rec["labels"].get("orc.kind"), "claude")
        self.assertEqual(rec["labels"].get("orc.project"), "orc")
        self.assertEqual(rec["labels"].get("orc.tab_label"), WORKER)
        self.assertNotIn("orc.session_id", rec["labels"])
        self.assertNotIn("--session-id", rec["argv"])

        env = fhc.env_of(self.hc, WORKER)
        self.assertEqual(env.get("LEAD_PRIVACY"), "required")
        path = env.get("PATH", "").split(os.pathsep)
        self.assertTrue(path[0] == str(SHIM), "hc 新窗格 PATH 的第一项不是检出里的外壳目录")

        self.assertEqual(fhc.keys(self.hc, WORKER), ["enter"])
        self.assertEqual(fhc.received(self.hc, WORKER), [BRIEF])

    def test_hc_resume_claude_sets_only_resume_and_records_orc_session_id(self):
        fhc.add_reaction(self.hc, on="send", who=WORKER, then=[{"status": "working"}])

        done = self.dispatch("--resume", "sess-resume-42")

        self.assertEqual(done.code, 0, done.out + done.err)
        launches = [rec for rec in fhc.launched(self.hc) if rec.get("name") == WORKER]
        self.assertEqual(len(launches), 1)
        argv = launches[0]["argv"]
        self.assertIn("--resume", argv)
        self.assertEqual(argv[argv.index("--resume") + 1], "sess-resume-42")
        self.assertNotIn("--session-id", argv)
        labels = fhc.labels_of(self.hc, WORKER)
        self.assertEqual(labels.get("orc.session_id"), "sess-resume-42")
        self.assertEqual(labels.get("orc.managed"), "1")

    def test_hc_existing_pane_preserves_start_agent_and_missing_workspace_message(self):
        fhc.add_terminal(self.hc, str(self.worktree), tid="t2", name="shell-t2")
        existing = run.lead(
            "roles.py",
            "dispatch",
            "implement",
            "--name",
            WORKER,
            "--pane",
            "t2",
            "--issue",
            ISSUE,
            "--prompt",
            BRIEF,
            "--coord-dir",
            str(self.coord),
            "--gate-passed",
            cwd=self.project,
            env=self.env,
        )
        self.assertEqual(existing.code, 4, existing.out + existing.err)
        self.assertIn("failed: hc does not support start_agent", existing.out)

        no_ws_env = {k: v for k, v in self.env.items() if k != "HC_TERMINAL_ID"}
        missing = self.dispatch(env=no_ws_env)
        self.assertEqual(missing.code, 4, missing.out + missing.err)
        self.assertEqual(missing.out.splitlines()[-1:], ["failed: missing HERDR_WORKSPACE_ID"])


if __name__ == "__main__":
    unittest.main()
