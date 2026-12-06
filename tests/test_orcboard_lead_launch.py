"""`orcboard lead` 起领队窗口的安全网（#129）：新窗口里带了什么环境、谁收到了什么话。

只经 `run.orcboard` 在子进程里起入口，herdr 是 `tests/support/fake_herdr.py` 的假世界。断言只看两样：假世界里的
状态（工作区、标签页、窗格的环境、AI、收到的话、关掉的东西），和进程的退出码、输出。不 mock 产品代码。

每条用例在临时目录里摆好：临时家目录下的 `project/<项目>` 是主检出（真 git 仓库，提交过一次）；它的
`.scratch/coord/dispatch.json` 是拦截设置；领队技能的替身是 `<临时目录>/skill/scripts/roles.py`，旁边的
`shim/gh`、`shim/git` 是外壳目录里的两个可执行文件。
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import fake_hc as fhc
from tests.support import fake_herdr as fh
from tests.support import run

PROJECT = "shop-demo"
LEAD = "lead-shop-demo"

# 领队技能 roles.py 的替身：只会回答 `get lead`。
ROLES_PY = """import sys

if sys.argv[1:] == ["get", "lead"]:
    print("--kind claude -- --model test-model")
    raise SystemExit(0)
raise SystemExit(2)
"""
SHIM = "#!/bin/sh\nexit 0\n"
BROKEN_JSON = '{"privacy": "required"'


class LeadLaunchCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.root = Path(tempfile.mkdtemp(prefix="orcboard-lead-launch-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.main = self.home / "project" / PROJECT
        self.main.mkdir(parents=True)
        self.git("init", "-q")
        (self.main / "README.md").write_text("# demo\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "init")
        scripts = self.root / "skill" / "scripts"
        self.shim = str(scripts / "shim")
        (scripts / "shim").mkdir(parents=True)
        self.roles_py = scripts / "roles.py"
        self.roles_py.write_text(ROLES_PY, encoding="utf-8")
        for name in ("gh", "git"):
            shim = scripts / "shim" / name
            shim.write_text(SHIM, encoding="utf-8")
            shim.chmod(0o755)
        self.state = fh.new_world(self.root / "herdr")
        fh.install_fake_herdr(self.state)

    # ── 夹具 ──────────────────────────────────────────────────────────
    def git(self, *args):
        done = run.run(["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "-C", self.main,
                        *args], cwd=self.root, env={"HOME": str(self.home)})
        self.assertEqual(done.code, 0, f"夹具里的 git {' '.join(args)} 失败：{done.err}")

    def privacy(self, value):
        coord = self.main / ".scratch" / "coord"
        coord.mkdir(parents=True, exist_ok=True)
        (coord / "dispatch.json").write_text(json.dumps({"privacy": value}), encoding="utf-8")

    def broken_setting(self):
        coord = self.main / ".scratch" / "coord"
        coord.mkdir(parents=True, exist_ok=True)
        (coord / "dispatch.json").write_text(BROKEN_JSON, encoding="utf-8")

    def existing_workspace(self):
        """工作区 w1（名字是项目名），一个标签页里一个窗格，停在主检出。"""
        fh.add_workspace(self.state, "w1", label=PROJECT, cwd=self.main)
        fh.add_tab(self.state, "w1:t1", ws="w1", label="shell")
        fh.add_pane(self.state, "w1:p1", tab="w1:t1", cwd=self.main)

    # ── 被测调用 ──────────────────────────────────────────────────────
    def lead(self):
        done = run.orcboard("lead", PROJECT, cwd=self.root, env={
            "HOME": str(self.home),
            "ORCBOARD_ROLES_PY": str(self.roles_py),
            "GIT_CEILING_DIRECTORIES": str(self.root),
        })
        # 每条用例都核：外壳目录连着后面的 PATH 不出现在输出里。
        self.assertNotIn(self.shim + os.pathsep, done.out, "标准输出里带出了 PATH 的值")
        self.assertNotIn(self.shim + os.pathsep, done.err, "标准错误里带出了 PATH 的值")
        return done

    # ── 读假世界 ──────────────────────────────────────────────────────
    def world(self):
        return fh.load(self.state)["machines"][""]

    def agents(self):
        """{AI 名字: 窗格}。"""
        return {agent["name"]: pane for pane, agent in self.world()["agents"].items()}

    def panes_of(self, tab_id):
        return [pane for pane, entry in self.world()["panes"].items() if entry["tab"] == tab_id]

    def prompts(self):
        return [record for record in fh.load(self.state)["records"] if record["action"] == "prompt"]

    def new_tab(self, before):
        """比 before 多出来的唯一一个标签页。"""
        added = [tab for tab in fh.tabs(self.state) if tab["tab_id"] not in before]
        self.assertEqual(len(added), 1, f"应当多出一个标签页：{added}")
        return added[0]

    # ── 断言 ──────────────────────────────────────────────────────────
    def assert_guarded(self, pane):
        env = fh.env_of(self.state, pane)
        self.assertEqual(env.get("LEAD_PRIVACY"), "required")
        path = env.get("PATH")
        self.assertIsNotNone(path, "新窗口没带 PATH")
        entries = path.split(os.pathsep)
        self.assertEqual(entries[0], self.shim, "外壳目录要排在 PATH 第一个")
        self.assertEqual(entries.count(self.shim), 1, "外壳目录在 PATH 里只出现一次")


class ExistingWorkspaceTest(LeadLaunchCase):
    def setUp(self):
        super().setUp()
        self.existing_workspace()

    def test_required_new_tab_carries_guard_and_lead_gets_prompt(self):
        """已有工作区、required：开一个 lead 标签页，窗格带拦截环境，上面的 lead-<项目> 收到 /lead。"""
        self.privacy("required")
        done = self.lead()
        self.assertEqual(done.code, 0, done.out + done.err)
        tab = self.new_tab({"w1:t1"})
        self.assertEqual(tab["label"], "lead")
        self.assertEqual([t["tab_id"] for t in fh.tabs(self.state, ws="w1")], ["w1:t1", tab["tab_id"]])
        panes = self.panes_of(tab["tab_id"])
        self.assertEqual(len(panes), 1)
        self.assert_guarded(panes[0])
        self.assertEqual(self.agents().get(LEAD), panes[0], "lead-<项目> 要起在新窗格上")
        self.assertEqual(fh.received(self.state, LEAD), ["/lead"])

    def test_off_new_tab_has_no_privacy_env(self):
        """privacy 是 off：照常启动，新窗格的环境里没有 LEAD_PRIVACY。"""
        self.privacy("off")
        done = self.lead()
        self.assertEqual(done.code, 0, done.out + done.err)
        panes = self.panes_of(self.new_tab({"w1:t1"})["tab_id"])
        self.assertEqual(len(panes), 1)
        self.assertNotIn("LEAD_PRIVACY", fh.env_of(self.state, panes[0]))

    def test_broken_setting_opens_nothing(self):
        """dispatch.json 不是合法 JSON：退出 1，不开工作区、不开标签页、不起 AI，输出里点出 dispatch.json。"""
        self.broken_setting()
        done = self.lead()
        self.assertEqual(done.code, 1, done.out + done.err)
        self.assertEqual(list(self.world()["workspaces"]), ["w1"])
        self.assertEqual([t["tab_id"] for t in fh.tabs(self.state)], ["w1:t1"])
        self.assertEqual(self.agents(), {})
        self.assertIn("dispatch.json", done.out + done.err)

    def test_current_lead_is_succeeded_by_next_lead(self):
        """已有现任领队：新 AI 叫 next-lead-…，收到 /lead succeed <现任的窗格>；现任什么都没收到。"""
        self.privacy("required")
        fh.add_agent(self.state, "w1:p1", name=LEAD)
        done = self.lead()
        self.assertEqual(done.code, 0, done.out + done.err)
        successors = [name for name in self.agents() if name.startswith("next-lead-")]
        self.assertEqual(len(successors), 1, f"应当起一个 next-lead-…：{sorted(self.agents())}")
        self.assertEqual(fh.received(self.state, successors[0]), ["/lead succeed w1:p1"])
        self.assertEqual(fh.received(self.state, LEAD), [])

    def test_agent_start_failure_keeps_tab_and_says_where(self):
        """起 AI 失败：退出 1，新标签页留着不关，输出里有新窗格的编号和 /lead，没人收到话。"""
        self.privacy("required")
        fh.add_failure(self.state, command="agent start", code="agent_not_ready")
        done = self.lead()
        self.assertEqual(done.code, 1, done.out + done.err)
        tab = self.new_tab({"w1:t1"})
        self.assertEqual(fh.closed(self.state), [])
        panes = self.panes_of(tab["tab_id"])
        self.assertEqual(len(panes), 1)
        self.assertIn(panes[0], done.out + done.err)
        self.assertIn("/lead", done.out + done.err)
        self.assertEqual(self.prompts(), [])


class NewWorkspaceTest(LeadLaunchCase):
    def test_required_new_workspace_carries_guard_and_lead_gets_prompt(self):
        """没有工作区、required：新建一个名字是项目名的工作区，窗格带拦截环境，lead-<项目> 收到 /lead。"""
        self.privacy("required")
        done = self.lead()
        self.assertEqual(done.code, 0, done.out + done.err)
        spaces = self.world()["workspaces"]
        self.assertEqual([ws["label"] for ws in spaces.values()], [PROJECT])
        tabs = fh.tabs(self.state, ws=next(iter(spaces)))
        self.assertEqual(len(tabs), 1)
        panes = self.panes_of(tabs[0]["tab_id"])
        self.assertEqual(len(panes), 1)
        self.assert_guarded(panes[0])
        self.assertEqual(self.agents().get(LEAD), panes[0], "lead-<项目> 要起在新窗格上")
        self.assertEqual(fh.received(self.state, LEAD), ["/lead"])


class HcLeadLaunchTest(LeadLaunchCase):
    """hc 端 `orcboard lead` 与 `orcboard lead-loop` 原地重启循环测试（#244）。"""

    def setUp(self):
        super().setUp()
        run.clear_fakes()
        self.hc = self.root / "hc" / "state.json"
        fhc.init_state(self.hc)
        fhc.install_fake_hc(self.hc)

    def _install_fake_claude(self, script_body):
        bin_dir = self.root / "fake-claude"
        bin_dir.mkdir(exist_ok=True)
        prog = bin_dir / "claude"
        prog.write_text(f"#!{sys.executable}\n" + script_body, encoding="utf-8")
        prog.chmod(0o755)
        return bin_dir

    def test_hc_lead_new_and_existing_workspace_and_successor_name(self):
        self.privacy("required")
        done = self.lead()
        self.assertEqual(done.code, 0, done.out + done.err)
        runs = fhc.launched(self.hc)
        self.assertEqual(len(runs), 1)
        first = runs[-1]
        self.assertEqual(first["name"], LEAD)
        self.assertTrue(first["no_parent"])
        self.assertEqual(first["labels"]["orc.managed"], "1")
        self.assertEqual(first["labels"]["orc.kind"], "claude")
        self.assertEqual(first["labels"]["orc.tab_label"], "lead")
        self.assertEqual(first["env"].get("ORCBOARD_LEAD_LOOP"), "1")
        self.assertEqual(first["env"].get("LEAD_PRIVACY"), "required")
        self.assertEqual(first["env"].get("PATH", "").split(os.pathsep)[0], self.shim)
        idx = first["argv"].index("lead-loop")
        self.assertEqual(first["argv"][idx:], ["lead-loop", "--", "--model", "test-model"])
        self.assertEqual(fhc.received(self.hc, first["tid"]), ["/lead"])

        # 已有 hc 领队时，接班名改用 lead-next-<ts>[:32]，发送 /lead succeed <pane>。
        done2 = self.lead()
        self.assertEqual(done2.code, 0, done2.out + done2.err)
        second = fhc.launched(self.hc)[-1]
        self.assertTrue(second["name"].startswith("lead-next-"), second["name"])
        self.assertLessEqual(len(second["name"]), 32)
        self.assertEqual(fhc.received(self.hc, second["tid"]), [f"/lead succeed {first['tid']}"])

    def test_hc_lead_keeps_pane_on_blocked_or_timeout(self):
        self.privacy("off")
        fhc.add_reaction(self.hc, on="run", who=LEAD, then=[{"status": "blocked"}])
        done = self.lead()
        self.assertEqual(done.code, 1, done.out + done.err)
        rec = fhc.launched(self.hc)[-1]
        self.assertEqual(fhc.killed(self.hc), [])
        self.assertEqual(fhc.removed(self.hc), [])
        text = done.out + done.err
        self.assertIn(rec["tid"], text)
        self.assertIn("/lead", text)
        self.assertEqual(fhc.received(self.hc, rec["tid"]), [])

    def test_hc_lead_keeps_pane_on_timeout(self):
        self.privacy("off")
        fhc.add_reaction(self.hc, on="run", who=LEAD, then=[{"status": "working"}])
        done = self.lead()
        self.assertEqual(done.code, 1, done.out + done.err)
        rec = fhc.launched(self.hc)[-1]
        self.assertEqual(fhc.killed(self.hc), [])
        self.assertEqual(fhc.removed(self.hc), [])
        text = done.out + done.err
        self.assertIn(rec["tid"], text)
        self.assertIn("/lead", text)
        self.assertEqual(fhc.received(self.hc, rec["tid"]), [])

    def test_hc_lead_loop_rotates_session_id_refreshes_seat_and_trips_breaker(self):
        tid = fhc.add_terminal(
            self.hc,
            str(self.main),
            tid="t1",
            name=LEAD,
            template="claude",
            status="idle",
            labels={"orc.project": PROJECT, "orc.kind": "claude", "orc.managed": "1"},
        )
        log_file = self.root / "claude-runs.jsonl"
        seat_script = Path(__file__).resolve().parent.parent / "skills" / "lead" / "scripts" / "seat.py"
        fake_claude = f"""
import json, os, subprocess, sys
from pathlib import Path

log = Path({str(log_file)!r})
args = sys.argv[1:]
sid = args[args.index("--session-id") + 1]
with open(os.environ["ORCBOARD_FAKE_HC_STATE"], encoding="utf-8") as fh_state:
    labels = json.load(fh_state)["machines"][""]["terminals"][os.environ["HC_TERMINAL_ID"]]["labels"]
count = len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0
log.open("a", encoding="utf-8").write(json.dumps({{"args": args, "sid": sid, "label_sid": labels.get("orc.session_id")}}) + "\\n")

# 第 1、2 轮模拟会话运行 /lead（check -> claim）刷新 seat.json。
check_res = subprocess.run([sys.executable, {str(seat_script)!r}, "check"], cwd={str(self.main)!r}, capture_output=True, text=True)
if check_res.returncode != 0:
    sys.stderr.write("expected free check on round: " + check_res.stdout + check_res.stderr)
    sys.exit(11)
claim_res = subprocess.run([sys.executable, {str(seat_script)!r}, "claim"], cwd={str(self.main)!r}, capture_output=True, text=True)
if claim_res.returncode != 0:
    sys.stderr.write("claim failed: " + claim_res.stdout + claim_res.stderr)
    sys.exit(12)
if os.environ.get("TEST_NONZERO") == "1":
    sys.exit(3)
sys.exit(0)
"""
        claude_dir = self._install_fake_claude(fake_claude)
        loop_env = {
            "HOME": str(self.home),
            "HC_TERMINAL_ID": tid,
            "ORCBOARD_LEAD_LOOP": "1",
        }
        # 连退 3 次 0（<60s）后熔断停止，并每次刷新 seat.json。
        res = run.orcboard("lead-loop", "--", "--model", "test-model", cwd=self.main, env=loop_env, path_first=[claude_dir])
        self.assertEqual(res.code, 1, res.out + res.err)
        self.assertIn("熔断", res.err)
        entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(entries), 3)
        self.assertEqual(entries[0]["args"][:4], ["--session-id", entries[0]["sid"], "--model", "test-model"])
        self.assertNotIn("/lead", entries[0]["args"])
        self.assertEqual(entries[1]["args"][-1], "/lead")
        self.assertEqual(entries[2]["args"][-1], "/lead")
        self.assertEqual(len({e["sid"] for e in entries}), 3)
        for entry in entries:
            self.assertEqual(entry["label_sid"], entry["sid"])
        seat_data = json.loads((self.main / ".scratch" / "coord" / "seat.json").read_text(encoding="utf-8"))
        self.assertEqual(seat_data["pane_id"], tid)
        self.assertEqual(seat_data["agent_session"], entries[-1]["sid"])

        # 非零退出码立即停，不再重启。
        log_file.unlink()
        nz = run.orcboard(
            "lead-loop", "--", "--model", "test-model",
            cwd=self.main, env={**loop_env, "TEST_NONZERO": "1"}, path_first=[claude_dir],
        )
        self.assertEqual(nz.code, 3, nz.out + nz.err)
        entries_nz = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(entries_nz), 1)

    def test_hc_lead_loop_handover_marker_syncs_seat_resets_breaker_and_clears_stale_marker(self):
        """有效交接标记退出 0 时同步 seat.json 过渡窗口、清零熔断计数并带 /lead 重启；无标记或过期标记不预同步，非零退出清理残留标记。"""
        tid = fhc.add_terminal(
            self.hc,
            str(self.main),
            tid="t1",
            name=LEAD,
            template="claude",
            status="idle",
            labels={"orc.project": PROJECT, "orc.kind": "claude", "orc.managed": "1"},
        )
        log_file = self.root / "claude-handover-runs.jsonl"
        seat_script = Path(__file__).resolve().parent.parent / "skills" / "lead" / "scripts" / "seat.py"
        coord_dir = self.main / ".scratch" / "coord"
        coord_dir.mkdir(parents=True, exist_ok=True)
        (coord_dir / "HANDOFF.md").write_text("正在想：收尾\n下一步：继续\n", encoding="utf-8")
        fake_claude = f"""
import json, os, subprocess, sys
from pathlib import Path

log = Path({str(log_file)!r})
coord_dir = Path({str(coord_dir)!r})
args = sys.argv[1:]
sid = args[args.index("--session-id") + 1]
with open(os.environ["ORCBOARD_FAKE_HC_STATE"], encoding="utf-8") as fh_state:
    labels = json.load(fh_state)["machines"][""]["terminals"][os.environ["HC_TERMINAL_ID"]]["labels"]
count = len(log.read_text(encoding="utf-8").splitlines()) if log.exists() else 0
seat_before = None
seat_file = coord_dir / "seat.json"
if seat_file.is_file():
    seat_before = json.loads(seat_file.read_text(encoding="utf-8"))
log.open("a", encoding="utf-8").write(json.dumps({{
    "args": args,
    "sid": sid,
    "label_sid": labels.get("orc.session_id"),
    "lead_loop_label": labels.get("orc.lead_loop"),
    "seat_before": seat_before,
}}) + "\\n")

check_res = subprocess.run([sys.executable, {str(seat_script)!r}, "check"], cwd={str(self.main)!r}, capture_output=True, text=True)
if check_res.returncode != 0:
    sys.stderr.write("expected free check on round: " + check_res.stdout + check_res.stderr)
    sys.exit(11)
claim_res = subprocess.run([sys.executable, {str(seat_script)!r}, "claim"], cwd={str(self.main)!r}, capture_output=True, text=True)
if claim_res.returncode != 0:
    sys.stderr.write("claim failed: " + claim_res.stdout + claim_res.stderr)
    sys.exit(12)
if os.environ.get("TEST_NONZERO") == "1":
    subprocess.run([sys.executable, {str(seat_script)!r}, "handover", "--mark-only"], cwd={str(self.main)!r}, check=True)
    sys.exit(3)
if count == 0 and os.environ.get("TEST_HANDOVER_FIRST") == "1":
    hand = subprocess.run([sys.executable, {str(seat_script)!r}, "handover", "--mark-only", "--reason", "context_limit"], cwd={str(self.main)!r}, capture_output=True, text=True)
    if hand.returncode != 0:
        sys.stderr.write("handover mark failed: " + hand.stdout + hand.stderr)
        sys.exit(13)
elif count == 1 and os.environ.get("TEST_EXPIRED_SECOND") == "1":
    (coord_dir / "handover-exit.json").write_text(json.dumps({{
        "version": 1,
        "pane_id": os.environ["HC_TERMINAL_ID"],
        "session_id": sid,
        "reason": "stale",
        "expires_epoch": 1.0,
    }}), encoding="utf-8")
sys.exit(0)
"""
        claude_dir = self._install_fake_claude(fake_claude)
        loop_env = {
            "HOME": str(self.home),
            "HC_TERMINAL_ID": tid,
            "ORCBOARD_LEAD_LOOP": "1",
        }

        # 1) 第 0 轮写有效 handover-exit.json 退出 0 -> 清标记、预同步 seat.json（含 previous_session 与 handover_until）、
        # 清零熔断计数，第 1 轮带全新 --session-id + /lead；第 1 轮写已过期标记、第 2/3 轮无标记均按 #244 换新 UUID + /lead 直至第 3 次连续无标记退出熔断。
        res = run.orcboard(
            "lead-loop", "--", "--model", "test-model",
            cwd=self.main, env={**loop_env, "TEST_HANDOVER_FIRST": "1", "TEST_EXPIRED_SECOND": "1"}, path_first=[claude_dir],
        )
        self.assertEqual(res.code, 1, res.out + res.err)
        self.assertIn("熔断", res.err)
        entries = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(entries), 4)
        self.assertEqual(entries[0]["args"][:4], ["--session-id", entries[0]["sid"], "--model", "test-model"])
        self.assertNotIn("/lead", entries[0]["args"])
        for idx in (1, 2, 3):
            self.assertEqual(entries[idx]["args"][:4], ["--session-id", entries[idx]["sid"], "--model", "test-model"])
            self.assertEqual(entries[idx]["args"][-1], "/lead")
            self.assertNotIn("--resume", entries[idx]["args"])
        self.assertEqual(len({e["sid"] for e in entries}), 4)
        for entry in entries:
            self.assertEqual(entry["label_sid"], entry["sid"])
            self.assertEqual(entry["lead_loop_label"], "1")
        # 第 1 轮启动前 seat.json 已被预同步到 uid1 并附带 previous_session=uid0 与 handover_until
        seat_r1 = entries[1]["seat_before"]
        self.assertIsNotNone(seat_r1)
        self.assertEqual(seat_r1["agent_session"], entries[1]["sid"])
        self.assertEqual(seat_r1["previous_session"], entries[0]["sid"])
        self.assertIn("handover_until", seat_r1)
        # 第 2 轮前（第 1 轮仅写入已过期标记）不得预同步 seat.json
        seat_r2 = entries[2]["seat_before"]
        self.assertEqual(seat_r2["agent_session"], entries[1]["sid"])
        self.assertNotIn("previous_session", seat_r2)
        self.assertFalse((coord_dir / "handover-exit.json").exists())

        # 2) 非零退出码立即停，不重启，并清理残留交接标记。
        log_file.unlink()
        nz = run.orcboard(
            "lead-loop", "--", "--model", "test-model",
            cwd=self.main, env={**loop_env, "TEST_NONZERO": "1"}, path_first=[claude_dir],
        )
        self.assertEqual(nz.code, 3, nz.out + nz.err)
        entries_nz = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(entries_nz), 1)
        self.assertFalse((coord_dir / "handover-exit.json").exists())

    def test_hc_lead_loop_round_two_puts_double_dash_before_lead_prompt(self):
        """#282 Bug B：第 2 轮起 `/lead` 前补一个 `--`，免得 `--add-dir <目录...>` 这种变长参数把 `/lead` 当成目录吞掉。

        改坏 `lead_loop` 让它照旧直接 append `/lead` 时，第 1 个子用例第 2、3 轮的命令行末尾少了 `--`，变红；
        参数里本来就有 `--` 时再补一个，第 2 个子用例第 2、3 轮多出一个 `--`，变红；第 1 轮附加了 `/lead` 也变红。
        """
        tid = fhc.add_terminal(
            self.hc,
            str(self.main),
            tid="t1",
            name=LEAD,
            template="claude",
            status="idle",
            labels={"orc.project": PROJECT, "orc.kind": "claude", "orc.managed": "1"},
        )
        extra_dir = self.root / "extra-skills"
        extra_dir.mkdir()
        log_file = self.root / "claude-argv.jsonl"
        # 假 claude 只记下自己收到的参数，退出 0；连退 3 次后 lead-loop 熔断，正好看到第 1、2、3 轮。
        fake_claude = f"""
import json, sys
from pathlib import Path

with Path({str(log_file)!r}).open("a", encoding="utf-8") as out:
    out.write(json.dumps(sys.argv[1:]) + "\\n")
sys.exit(0)
"""
        claude_dir = self._install_fake_claude(fake_claude)
        loop_env = {"HOME": str(self.home), "HC_TERMINAL_ID": tid, "ORCBOARD_LEAD_LOOP": "1"}

        cases = (
            (
                "末尾是 --add-dir <目录>、原参数里没有 --",
                ["--model", "test-model", "--add-dir", str(extra_dir)],
                ["--model", "test-model", "--add-dir", str(extra_dir)],
                ["--model", "test-model", "--add-dir", str(extra_dir), "--", "/lead"],
            ),
            (
                "原参数已经以 -- 收尾",
                ["--add-dir", str(extra_dir), "--"],
                ["--add-dir", str(extra_dir), "--"],
                ["--add-dir", str(extra_dir), "--", "/lead"],
            ),
        )
        for label, loop_args, round_one_tail, later_tail in cases:
            with self.subTest(label):
                log_file.unlink(missing_ok=True)
                res = run.orcboard("lead-loop", "--", *loop_args, cwd=self.main, env=loop_env, path_first=[claude_dir])
                self.assertEqual(res.code, 1, res.out + res.err)
                self.assertIn("熔断", res.err)
                rounds = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(len(rounds), 3, rounds)
                for idx, argv in enumerate(rounds):
                    self.assertEqual(argv[:1], ["--session-id"], argv)
                    tail = round_one_tail if idx == 0 else later_tail
                    self.assertEqual(argv[2:], tail, f"第 {idx + 1} 轮的命令行：{argv}")


class CrossBackendLeadLaunchTest(LeadLaunchCase):
    """跨后端场景下 `orcboard lead` 的 `is_hc` 判定必须与 `terminal.launch` 一致（#244）。"""

    def setUp(self):
        super().setUp()
        self.hc = self.root / "hc" / "state.json"
        fhc.init_state(self.hc)
        fhc.install_fake_hc(self.hc)
        self.other = self.root / "other-proj"
        self.other.mkdir()

    def lead_with(self, extra_env=None):
        env = {
            "HOME": str(self.home),
            "ORCBOARD_ROLES_PY": str(self.roles_py),
            "GIT_CEILING_DIRECTORIES": str(self.root),
        }
        if extra_env:
            env.update(extra_env)
        done = run.orcboard("lead", PROJECT, cwd=self.root, env=env)
        self.assertNotIn(self.shim + os.pathsep, done.out)
        self.assertNotIn(self.shim + os.pathsep, done.err)
        return done

    def test_herdr_only_project_launches_in_herdr_even_inside_hc_terminal(self):
        self.existing_workspace()
        caller_tid = fhc.add_terminal(
            self.hc,
            str(self.other),
            tid="t9",
            name="lead-other",
            template="claude",
            status="idle",
            labels={"orc.project": "other-proj", "orc.kind": "claude"},
        )
        done = self.lead_with({"HC_TERMINAL_ID": caller_tid})
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(fhc.launched(self.hc), [])
        self.assertIn(LEAD, self.agents())
        self.assertEqual(fh.received(self.state, LEAD), ["/lead"])
        self.assertEqual(self.world()["agents"][self.agents()[LEAD]]["args"], ["--model", "test-model"])

    def test_hc_only_project_launches_in_hc_even_outside_hc_with_herdr_running(self):
        fh.add_workspace(self.state, "w9", label="other-proj", cwd=self.other)
        fh.add_tab(self.state, "w9:t1", ws="w9", label="work")
        fh.add_pane(self.state, "w9:p1", tab="w9:t1", cwd=self.other)
        fhc.add_terminal(
            self.hc,
            str(self.main),
            tid="t1",
            name="orc-x1",
            template="claude",
            status="idle",
            labels={"orc.project": PROJECT, "orc.kind": "claude"},
        )
        before_tabs = fh.tabs(self.state)
        done = self.lead_with()
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(fh.tabs(self.state), before_tabs)
        runs = fhc.launched(self.hc)
        self.assertEqual(len(runs), 1)
        self.assertEqual(runs[0]["name"], LEAD)
        self.assertIn("lead-loop", runs[0]["argv"])
        self.assertEqual(runs[0]["env"].get("ORCBOARD_LEAD_LOOP"), "1")
        self.assertEqual(fhc.received(self.hc, runs[0]["tid"]), ["/lead"])

    def test_dual_backend_current_lead_in_hc_matches_launch_backend(self):
        self.existing_workspace()
        hc_lead_tid = fhc.add_terminal(
            self.hc,
            str(self.main),
            tid="t1",
            name=LEAD,
            template="claude",
            status="idle",
            labels={"orc.project": PROJECT, "orc.kind": "claude"},
        )

        # 不在 hc 终端且 herdr 正常时：与 launch 一同落到 herdr，使用 next-lead- 与 ["--model", "test-model"]。
        done_herdr = self.lead_with()
        self.assertEqual(done_herdr.code, 0, done_herdr.out + done_herdr.err)
        self.assertEqual(fhc.launched(self.hc), [])
        herdr_successors = [n for n in self.agents() if n.startswith("next-lead-")]
        self.assertEqual(len(herdr_successors), 1, self.agents())
        pane_h = self.agents()[herdr_successors[0]]
        self.assertEqual(self.world()["agents"][pane_h]["args"], ["--model", "test-model"])
        self.assertEqual(fh.received(self.state, herdr_successors[0]), [f"/lead succeed {hc_lead_tid}"])

        # 在 hc 终端里：与 launch 一同落到 hc，使用 lead-next- 与 lead-loop。
        done_hc = self.lead_with({"HC_TERMINAL_ID": hc_lead_tid})
        self.assertEqual(done_hc.code, 0, done_hc.out + done_hc.err)
        runs = fhc.launched(self.hc)
        self.assertEqual(len(runs), 1)
        self.assertTrue(runs[0]["name"].startswith("lead-next-"), runs[0]["name"])
        idx = runs[0]["argv"].index("lead-loop")
        self.assertEqual(runs[0]["argv"][idx:], ["lead-loop", "--", "--model", "test-model"])
        self.assertEqual(fhc.received(self.hc, runs[0]["tid"]), [f"/lead succeed {hc_lead_tid}"])

    def _run_lead_cli(self, *cli_args, extra_env=None):
        env = {
            "HOME": str(self.home),
            "ORCBOARD_ROLES_PY": str(self.roles_py),
            "GIT_CEILING_DIRECTORIES": str(self.root),
        }
        if extra_env:
            env.update(extra_env)
        done = run.orcboard("lead", *cli_args, cwd=self.root, env=env)
        self.assertNotIn(self.shim + os.pathsep, done.out)
        self.assertNotIn(self.shim + os.pathsep, done.err)
        return done

    def _setup_herdr_existing_lead(self):
        self.existing_workspace()
        fh.add_agent(self.state, "w1:p1", name=LEAD)
        return fh.tabs(self.state), fh.load(self.state)["machines"][""]["panes"]

    def _write_dispatch(self, payload, repo_dir=None):
        target_repo = Path(repo_dir) if repo_dir is not None else self.main
        coord = target_repo / ".scratch" / "coord"
        coord.mkdir(parents=True, exist_ok=True)
        (coord / "dispatch.json").write_text(json.dumps(payload), encoding="utf-8")

    def test_switch_to_hc_when_herdr_has_lead_and_hc_is_empty(self):
        # 1) 无开关仍走老 herdr（不扰动既有默认行为）。
        self._setup_herdr_existing_lead()
        default_done = self._run_lead_cli(PROJECT)
        self.assertEqual(default_done.code, 0, default_done.out + default_done.err)
        self.assertEqual(fhc.launched(self.hc), [])
        self.assertTrue(any(name.startswith("next-lead-") for name in self.agents()))

        # 2) 四种切 hc 入口（--hc 前置、--hc 后置、--backend hc、--backend=hc、环境变量、dispatch.json）
        #    在 in_herdr=True, in_hc=False 且无 HC_TERMINAL_ID 时均通过 _hc 新建工作区启动 lead-loop 并发 /lead，老 herdr 零改动。
        cases = (
            ("hc_after", (PROJECT, "--hc"), None, {"privacy": "required"}),
            ("hc_before", ("--hc", PROJECT), None, {"privacy": "required"}),
            ("backend_flag", (PROJECT, "--backend", "hc"), None, {"privacy": "off"}),
            ("backend_eq_before", ("--backend=hc", PROJECT), None, {"privacy": "off"}),
            ("env_var", (PROJECT,), {"ORCBOARD_TERMINAL_BACKEND": "hc"}, {"privacy": "off"}),
            ("dispatch_json", (PROJECT,), None, {"privacy": "required", "backend": "hc"}),
        )
        for label, cli_args, extra_env, dispatch_cfg in cases:
            with self.subTest(case=label):
                self.doCleanups()
                self.setUp()
                tabs_before, panes_before = self._setup_herdr_existing_lead()
                self._write_dispatch(dispatch_cfg)
                done = self._run_lead_cli(*cli_args, extra_env=extra_env)
                self.assertEqual(done.code, 0, done.out + done.err)
                self.assertEqual(fh.tabs(self.state), tabs_before)
                self.assertEqual(fh.load(self.state)["machines"][""]["panes"], panes_before)
                self.assertEqual(fh.closed(self.state), [])
                self.assertEqual(fh.received(self.state, LEAD), [])
                runs = fhc.launched(self.hc)
                self.assertEqual(len(runs), 1)
                self.assertEqual(runs[0]["name"], LEAD)
                self.assertIn("lead-loop", runs[0]["argv"])
                self.assertEqual(runs[0]["env"].get("ORCBOARD_LEAD_LOOP"), "1")
                self.assertEqual(fhc.received(self.hc, runs[0]["tid"]), ["/lead"])

    def test_backend_priority_cli_beats_env_beats_dispatch_json(self):
        # 1) 优先级：CLI > ORCBOARD_TERMINAL_BACKEND > dispatch.json
        tabs_before, _ = self._setup_herdr_existing_lead()
        self._write_dispatch({"privacy": "off", "backend": "herdr"})
        env_beats_cfg = self._run_lead_cli(PROJECT, extra_env={"ORCBOARD_TERMINAL_BACKEND": "hc"})
        self.assertEqual(env_beats_cfg.code, 0, env_beats_cfg.out + env_beats_cfg.err)
        self.assertEqual(fh.tabs(self.state), tabs_before)
        self.assertEqual(len(fhc.launched(self.hc)), 1)

        self.doCleanups()
        self.setUp()
        self._setup_herdr_existing_lead()
        self._write_dispatch({"privacy": "off", "backend": "hc"})
        cli_beats_env = self._run_lead_cli(
            PROJECT, "--backend", "herdr", extra_env={"ORCBOARD_TERMINAL_BACKEND": "hc"}
        )
        self.assertEqual(cli_beats_env.code, 0, cli_beats_env.out + cli_beats_env.err)
        self.assertEqual(fhc.launched(self.hc), [])
        self.assertTrue(any(name.startswith("next-lead-") for name in self.agents()))

    def test_checkout_dispatch_backend_rechecks_and_isolates_current(self):
        # ~/project/<project> 无仓库、仅由工作区窗格检出 checkouts 的 dispatch.json 发现 "backend": "herdr" 时：
        # 即便 hc 已有同名领队且在 HC_TERMINAL_ID 内，也重查隔离到 herdr 并仅在 herdr 内重算 current（发 /lead 而非 /lead succeed）。
        shutil.rmtree(self.main)
        ext_repo = self.root / "external" / "shop-repo"
        ext_repo.mkdir(parents=True)
        for git_args in (
            ("init", "-q"),
            ("commit", "--allow-empty", "-q", "-m", "init"),
        ):
            res = run.run(
                ["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "-C", ext_repo, *git_args],
                cwd=self.root,
                env={"HOME": str(self.home)},
            )
            self.assertEqual(res.code, 0, res.err)
        self._write_dispatch({"privacy": "off", "backend": "herdr"}, repo_dir=ext_repo)
        fh.add_workspace(self.state, "w1", label=PROJECT, cwd=ext_repo)
        fh.add_tab(self.state, "w1:t1", ws="w1", label="work")
        fh.add_pane(self.state, "w1:p1", tab="w1:t1", cwd=ext_repo)
        hc_tid = fhc.add_terminal(
            self.hc,
            str(ext_repo),
            tid="t1",
            name=LEAD,
            template="claude",
            status="idle",
            labels={"orc.project": PROJECT, "orc.kind": "claude"},
        )
        recheck_done = self._run_lead_cli(PROJECT, extra_env={"HC_TERMINAL_ID": hc_tid})
        self.assertEqual(recheck_done.code, 0, recheck_done.out + recheck_done.err)
        self.assertEqual(fhc.launched(self.hc), [])
        self.assertEqual(fhc.received(self.hc, hc_tid), [])
        self.assertIn(LEAD, self.agents())
        self.assertEqual(fh.received(self.state, LEAD), ["/lead"])

    def test_invalid_cli_flags_env_and_dispatch_backend_exit_nonzero_without_launch(self):
        tabs_before, _ = self._setup_herdr_existing_lead()
        for bad_cli in (
            ("--hc", "--backend", "herdr", PROJECT),
            ("--backend", "hc", "--backend", "herdr", PROJECT),
            ("--hc",),
            ("--backend", "tmux", PROJECT),
            (PROJECT, "--backend=tmux"),
            (PROJECT, "--unknown"),
            (PROJECT, "extra"),
        ):
            with self.subTest(bad_cli=bad_cli):
                res = self._run_lead_cli(*bad_cli)
                self.assertEqual(res.code, 2, res.out + res.err)
                self.assertEqual(fh.tabs(self.state), tabs_before)
                self.assertEqual(fhc.launched(self.hc), [])

        for bad_env in ("tmux", "HC", "  "):
            with self.subTest(bad_env=bad_env):
                res = self._run_lead_cli(PROJECT, extra_env={"ORCBOARD_TERMINAL_BACKEND": bad_env})
                self.assertEqual(res.code, 1, res.out + res.err)
                self.assertEqual(fh.tabs(self.state), tabs_before)
                self.assertEqual(fhc.launched(self.hc), [])

        for bad_cfg in ("tmux", 123, None, True):
            with self.subTest(bad_cfg=bad_cfg):
                self._write_dispatch({"privacy": "off", "backend": bad_cfg})
                res = self._run_lead_cli(PROJECT)
                self.assertEqual(res.code, 1, res.out + res.err)
                self.assertEqual(fh.tabs(self.state), tabs_before)
                self.assertEqual(fhc.launched(self.hc), [])


if __name__ == "__main__":
    unittest.main()
