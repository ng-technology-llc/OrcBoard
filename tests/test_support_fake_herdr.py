"""tests/support/fake_herdr.py：测试用的假 herdr 本身（#55）。"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from orc.base import _herdr
from tests.support import clock
from tests.support import fake_herdr as fh
from tests.support.run import clear_fakes, run

REPO = Path(__file__).resolve().parent.parent
sys.path.append(str(REPO / "skills" / "lead" / "scripts"))
import roles  # noqa: E402
import seat  # noqa: E402

# 「真实数据的样子」里的字段名。
AGENT_KEYS = {
    "agent", "agent_session", "agent_status", "completion_seq", "cwd", "focused", "foreground_cwd", "name",
    "pane_id", "revision", "state_change_seq", "tab_id", "terminal_id", "terminal_title",
    "terminal_title_stripped", "workspace_id",
}
AGENT_INFO_KEYS = {
    "agent", "agent_session", "agent_status", "cwd", "focused", "foreground_cwd", "interactive_ready", "name",
    "pane_id", "revision", "state_change_seq", "tab_id", "terminal_id", "terminal_title",
    "terminal_title_stripped", "workspace_id",
}
PANE_KEYS = {
    "agent", "agent_session", "agent_status", "cwd", "focused", "foreground_cwd", "pane_id", "revision", "scroll",
    "tab_id", "terminal_id", "terminal_title", "terminal_title_stripped", "workspace_id",
}
# 没有 AI 的窗格：真 herdr 0.9.5 不带 `agent`、`agent_session` 两个键（#97）。
NO_AGENT_PANE_KEYS = {
    "agent_status", "cwd", "focused", "foreground_cwd", "pane_id", "revision", "scroll", "tab_id", "terminal_id",
    "terminal_title", "terminal_title_stripped", "workspace_id",
}
SESSION_KEYS = {"agent", "kind", "source", "value"}
SCROLL_KEYS = {"max_offset_from_bottom", "offset_from_bottom", "viewport_rows"}
TAB_KEYS = {"agent_status", "focused", "label", "number", "pane_count", "tab_id", "workspace_id"}
WORKSPACE_KEYS = {"active_tab_id", "agent_status", "focused", "label", "number", "pane_count", "tab_count",
                  "workspace_id"}
SNAPSHOT_KEYS = {"agents", "panes", "tabs", "workspaces", "layouts", "focused_pane_id", "focused_tab_id",
                 "focused_workspace_id", "protocol", "version"}
LAYOUT_KEYS = {"area", "focused_pane_id", "panes", "splits", "tab_id", "workspace_id", "zoomed"}
LAYOUT_PANE_KEYS = {"focused", "pane_id", "rect"}
PROCESS_INFO_KEYS = {"pane_id", "shell_pid", "foreground_process_group_id", "foreground_processes"}
FOREGROUND_KEYS = {"pid", "name", "argv", "cmdline", "cwd"}
MACHINE_KEYS = {"id", "label", "target", "session", "enabled", "selected"}

# exec 用：把标准输入写进第一个参数指的文件。
WRITE_STDIN = [sys.executable, "-c", "import sys; open(sys.argv[1], 'w').write(sys.stdin.read())"]


def completed(done, argv=("herdr",)):
    return subprocess.CompletedProcess(list(argv), done.code, done.out, done.err)


def error_code(done):
    return json.loads(done.err)["error"]["code"]


class FakeHerdrTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="fake-herdr-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.state = fh.new_world(self.tmp / "world")
        fh.install_fake_herdr(self.state)

    def herdr(self, *args, **kw):
        return run(["herdr", *args], cwd=self.tmp, **kw)

    def ok(self, *args):
        done = self.herdr(*args)
        self.assertEqual(done.code, 0, f"herdr {' '.join(args)}: {done.err}")
        return done

    def ok_json(self, *args):
        return json.loads(self.ok(*args).out)

    def directory(self, name):
        path = self.tmp / name
        path.mkdir(exist_ok=True)
        return str(path)

    def build_world(self):
        """两个工作区、三个标签页、四个窗格、三个 AI；w1:p2 上没有 AI，orc-x7 聚焦。"""
        s, d = self.state, self.directory("repo")
        fh.add_workspace(s, "w1", label="orc", cwd=d)
        fh.add_workspace(s, "w2", label="other", cwd=d)
        fh.add_tab(s, "w1:t1", ws="w1", label="lead")
        fh.add_tab(s, "w1:t2", ws="w1", label="orc-x7")
        fh.add_tab(s, "w2:t1", ws="w2", label="side")
        fh.add_pane(s, "w1:p1", tab="w1:t1", cwd=d, screen="lead screen")
        fh.add_pane(s, "w1:p2", tab="w1:t1", cwd=d, screen="spare screen")
        fh.add_pane(s, "w1:p3", tab="w1:t2", cwd=d, screen="one\ntwo\nthree",
                    screens={"visible": "visible part"}, ansi="\x1b[1mbold\x1b[0m")
        fh.add_pane(s, "w2:p1", tab="w2:t1", cwd=d, screen="side screen")
        fh.add_agent(s, "w1:p1", name="orc-lead")
        fh.add_agent(s, "w1:p3", name="orc-x7", focused=True, title="\x1b[1mworker\x1b[0m")
        fh.add_agent(s, "w2:p1", name="orc-x9", kind="agy", status="working")

    # 形状

    def assert_agent_entry(self, entry, keys):
        self.assertEqual(set(entry), keys)
        self.assertEqual(set(entry["agent_session"]), SESSION_KEYS)
        self.assertIsInstance(entry["focused"], bool)
        self.assertIsInstance(entry["revision"], int)
        self.assertNotIsInstance(entry["revision"], bool)

    def assert_pane_entry(self, entry, keys=PANE_KEYS):
        self.assertEqual(set(entry), keys)
        self.assertEqual(set(entry["scroll"]), SCROLL_KEYS)
        self.assertIsInstance(entry["focused"], bool)
        self.assertIsInstance(entry["revision"], int)
        self.assertNotIsInstance(entry["revision"], bool)
        if keys == PANE_KEYS:
            self.assertEqual(set(entry["agent_session"]), SESSION_KEYS)
        else:
            self.assertEqual(entry["agent_status"], "unknown")

    def assert_world_pane_entry(self, entry):
        """build_world 里只有 w1:p2 上没有 AI。"""
        self.assert_pane_entry(entry, NO_AGENT_PANE_KEYS if entry["pane_id"] == "w1:p2" else PANE_KEYS)

    def assert_numbered(self, entry, keys):
        self.assertEqual(set(entry), keys)
        self.assertIsInstance(entry["focused"], bool)
        self.assertIsInstance(entry["number"], int)
        self.assertNotIsInstance(entry["number"], bool)

    def assert_outer(self, data, ident, rtype):
        self.assertEqual(data["id"], ident)
        self.assertEqual(data["result"]["type"], rtype)

    def test_every_subcommand_answers_in_the_real_shape(self):
        self.build_world()
        d = self.directory("new")

        data = self.ok_json("agent", "list")
        self.assert_outer(data, "cli:agent:list", "agent_list")
        self.assertEqual(len(data["result"]["agents"]), 3)
        for entry in data["result"]["agents"]:
            self.assert_agent_entry(entry, AGENT_KEYS)

        for args in (("agent", "get", "orc-x7"), ("agent", "wait", "orc-x7", "--timeout", "60000")):
            data = self.ok_json(*args)
            self.assert_outer(data, f"cli:agent:{args[1]}", "agent_info")
            self.assert_agent_entry(data["result"]["agent"], AGENT_INFO_KEYS)

        self.assertEqual(self.ok("agent", "read", "orc-x7", "--source", "visible").out, "visible part\n")

        data = self.ok_json("pane", "list")
        self.assert_outer(data, "cli:pane:list", "pane_list")
        self.assertEqual(len(data["result"]["panes"]), 4)
        for entry in data["result"]["panes"]:
            self.assert_world_pane_entry(entry)
        data = self.ok_json("pane", "get", "w1:p2")
        self.assert_outer(data, "cli:pane:get", "pane_info")
        self.assert_pane_entry(data["result"]["pane"], NO_AGENT_PANE_KEYS)
        self.assertEqual(self.ok("pane", "read", "w1:p3", "--source", "recent", "--lines", "2").out, "two\nthree\n")

        data = self.ok_json("pane", "process-info", "--pane", "w1:p1")
        self.assert_outer(data, "cli:pane:process-info", "pane_process_info")
        info = data["result"]["process_info"]
        self.assertEqual(set(info), PROCESS_INFO_KEYS)
        self.assertIsInstance(info["shell_pid"], int)

        data = self.ok_json("tab", "list")
        self.assert_outer(data, "cli:tab:list", "tab_list")
        self.assertEqual(len(data["result"]["tabs"]), 3)
        for entry in data["result"]["tabs"]:
            self.assert_numbered(entry, TAB_KEYS)
        data = self.ok_json("tab", "get", "w1:t1")
        self.assert_outer(data, "cli:tab:get", "tab_info")
        self.assert_numbered(data["result"]["tab"], TAB_KEYS)

        data = self.ok_json("workspace", "list")
        self.assert_outer(data, "cli:workspace:list", "workspace_list")
        self.assertEqual(len(data["result"]["workspaces"]), 2)
        for entry in data["result"]["workspaces"]:
            self.assert_numbered(entry, WORKSPACE_KEYS)
        data = self.ok_json("workspace", "get", "w2")
        self.assert_outer(data, "cli:workspace:get", "workspace_info")
        self.assert_numbered(data["result"]["workspace"], WORKSPACE_KEYS)

        data = self.ok_json("api", "snapshot")
        self.assert_outer(data, "cli:api:snapshot", "api_snapshot")
        snap = data["result"]["snapshot"]
        self.assertEqual(set(snap), SNAPSHOT_KEYS)
        self.assertEqual(snap["focused_pane_id"], "w1:p3")
        for entry in snap["agents"]:
            self.assert_agent_entry(entry, AGENT_KEYS)
        for entry in snap["panes"]:
            self.assert_world_pane_entry(entry)
        self.assertEqual(len(snap["layouts"]), 3)
        for layout in snap["layouts"]:
            self.assertEqual(set(layout), LAYOUT_KEYS)
            for entry in layout["panes"]:
                self.assertEqual(set(entry), LAYOUT_PANE_KEYS)
                self.assertIsInstance(entry["focused"], bool)

        self.assertEqual(json.loads(self.ok("machine", "list", "--json").out), [])

        # 写命令：成功时那一行是推测，只看退出码。
        self.ok("agent", "prompt", "orc-x7", "hi")
        self.ok("agent", "send-keys", "orc-x7", "enter")
        self.ok("agent", "start", "orc-x8", "--pane", "w1:p2", "--kind", "claude", "--timeout", "90000",
                "--", "--model", "m")
        self.ok("agent", "rename", "w1:p1", "orc-lead2")
        self.ok("agent", "focus", "orc-x9")
        self.ok("pane", "run", "w1:p2", "make test")
        created = self.ok_json("tab", "create", "--workspace", "w2", "--cwd", d, "--label", "orc-x8", "--no-focus")
        self.assert_outer(created, "cli:tab:create", "tab_create")
        self.assert_pane_entry(created["result"]["root_pane"], NO_AGENT_PANE_KEYS)
        self.assert_numbered(created["result"]["tab"], TAB_KEYS)
        made = self.ok_json("workspace", "create", "--cwd", d, "--label", "spare", "--no-focus")
        self.assert_outer(made, "cli:workspace:create", "workspace_create")
        self.assert_numbered(made["result"]["workspace"], WORKSPACE_KEYS)
        self.assert_pane_entry(made["result"]["root_pane"], NO_AGENT_PANE_KEYS)
        self.ok("workspace", "rename", "w2", "renamed")
        self.ok("pane", "close", created["result"]["root_pane"]["pane_id"])
        self.ok("tab", "close", made["result"]["workspace"]["active_tab_id"])

        agents = self.ok_json("agent", "list")["result"]["agents"]
        self.assertEqual(sorted(a["name"] for a in agents), ["orc-lead2", "orc-x7", "orc-x8", "orc-x9"])
        self.assertEqual(fh.load(self.state)["machines"][""]["agents"]["w1:p2"]["args"], ["--model", "m"])

    def test_pane_without_agent_has_no_agent_keys(self):
        s, d = self.state, self.directory("repo")
        fh.add_workspace(s, "w1", label="orc", cwd=d)
        fh.add_tab(s, "w1:t1", ws="w1", label="t")
        fh.add_pane(s, "w1:p1", tab="w1:t1", cwd=d)
        fh.add_pane(s, "w1:p2", tab="w1:t1", cwd=d)
        fh.add_agent(s, "w1:p1", name="orc-x1")

        listed = {p["pane_id"]: p for p in self.ok_json("pane", "list")["result"]["panes"]}
        got = self.ok_json("pane", "get", "w1:p2")["result"]["pane"]
        snapped = {p["pane_id"]: p for p in self.ok_json("api", "snapshot")["result"]["snapshot"]["panes"]}
        for where, without, with_agent in (("pane list", listed["w1:p2"], listed["w1:p1"]),
                                            ("pane get", got, None),
                                            ("api snapshot", snapped["w1:p2"], snapped["w1:p1"])):
            with self.subTest(where):
                self.assertEqual(set(without), NO_AGENT_PANE_KEYS)
                self.assertEqual(without["agent_status"], "unknown")
                if with_agent is not None:
                    self.assertEqual(set(with_agent), PANE_KEYS)
                    self.assertEqual(with_agent["agent"], "claude")
        self.assertEqual(set(self.ok_json("pane", "get", "w1:p1")["result"]["pane"]), PANE_KEYS)

    def test_agent_read_and_pane_read_sources(self):
        self.build_world()
        self.assertEqual(self.ok("agent", "read", "w1:p3").out, "one\ntwo\nthree\n")
        self.assertEqual(self.ok("agent", "read", "orc-x7", "--source", "detection").out, "one\ntwo\nthree\n")
        self.assertEqual(self.ok("agent", "read", "orc-x7", "--ansi").out, "\x1b[1mbold\x1b[0m\n")
        self.assertEqual(self.ok("pane", "read", "w1:p3", "--format", "ansi").out, "\x1b[1mbold\x1b[0m\n")
        self.assertEqual(self.ok("pane", "read", "w1:p1", "--format", "ansi").out, "lead screen\n")
        self.assertEqual(self.herdr("pane", "read", "w1:p3", "--source", "nope").code, 2)
        self.assertEqual(self.ok("pane", "read", "w1:p3", "--lines", "1").out, "three\n")
        self.assertEqual(self.ok("pane", "read", "w1:p3", "--lines", "0").out, "")
        self.assertEqual(self.ok("agent", "read", "orc-x7", "--lines", "0").out, "")

    # 缺键的几种

    def test_missing_keys_and_normalize_agents(self):
        s, d = self.state, self.directory("repo")
        fh.add_workspace(s, "w1", label="orc", cwd=d)
        fh.add_tab(s, "w1:t1", ws="w1", label="t")
        for pane in ("w1:p1", "w1:p2", "w1:p3", "w1:p4"):
            fh.add_pane(s, pane, tab="w1:t1", cwd=d)
        fh.add_agent(s, "w1:p1", name=None)
        fh.add_agent(s, "w1:p2", name="orc-x2", kind="agy", has_agent_key=False)
        fh.add_agent(s, "w1:p3", name="orc-x3", has_agent_key=False, session_kind=False)
        fh.add_agent(s, "w1:p4", name="orc-x4")

        listed = {a["pane_id"]: a for a in self.ok_json("agent", "list")["result"]["agents"]}
        self.assertNotIn("name", listed["w1:p1"])
        self.assertNotIn("agent", listed["w1:p2"])
        self.assertEqual(listed["w1:p2"]["agent_session"]["agent"], "agy")
        self.assertNotIn("agent", listed["w1:p3"])
        self.assertNotIn("agent", listed["w1:p3"]["agent_session"])
        self.assertEqual(listed["w1:p4"]["agent"], "claude")

        snap = self.ok_json("api", "snapshot")["result"]["snapshot"]
        self.assertNotIn("agent", {a["pane_id"]: a for a in snap["agents"]}["w1:p2"])
        normal = _herdr.normalize_agents(snap)
        self.assertEqual(
            [(a["pane_id"], a["agent"], a["name"]) for a in normal["agents"]],
            [("w1:p1", "claude", ""), ("w1:p2", "agy", "orc-x2"), ("w1:p4", "claude", "orc-x4")],
        )

    # 写命令

    def test_tab_create_records_env_focus_and_is_read_by_roles(self):
        self.build_world()
        d = self.directory("D")
        done = self.ok("tab", "create", "--workspace", "w1", "--cwd", d, "--label", "orc-x77", "--no-focus",
                       "--env", "LEAD_PRIVACY=required", "--env", "PATH=/a:/b")
        made = [t for t in fh.tabs(self.state) if t["label"] == "orc-x77"]
        self.assertEqual(len(made), 1)
        self.assertEqual(made[0]["cwd"], d)
        data = json.loads(done.out)
        pane = data["result"]["root_pane"]["pane_id"]
        self.assertEqual(data["result"]["tab"]["tab_id"], made[0]["tab_id"])
        self.assertEqual(fh.env_of(self.state, pane), {"LEAD_PRIVACY": "required", "PATH": "/a:/b"})
        self.assertEqual(fh.focused(self.state), "w1:p3")

        # roles 自己的 `herdr tab create` 经同一个入口起，按它的读法读出编号。
        coord = self.directory("coord")
        with mock.patch.object(roles, "run_captured", lambda cmd: completed(run(cmd, cwd=self.tmp), cmd)):
            code, info, err = roles.create_herdr_tab("w1", d, "orc-x78", coord_dir=coord)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual([t["tab_id"] for t in fh.tabs(self.state) if t["label"] == "orc-x78"], [info["tab_id"]])
        self.assertEqual(fh.env_of(self.state, info["pane_id"]), {})
        self.assertEqual(fh.focused(self.state), "w1:p3")

        done = self.ok("tab", "create", "--workspace", "w1", "--cwd", d, "--label", "orc-x79")
        self.assertEqual(fh.focused(self.state), json.loads(done.out)["result"]["root_pane"]["pane_id"])

        self.assertEqual(self.herdr("tab", "create", "--workspace", "w1", "--label", "orc-x80").code, 2)

    def test_close_takes_tab_with_last_pane(self):
        self.build_world()
        self.ok("pane", "close", "w1:p2")
        self.assertEqual([t["tab_id"] for t in fh.tabs(self.state)], ["w1:t1", "w1:t2", "w2:t1"])
        self.ok("pane", "close", "w1:p3")
        self.assertEqual([t["tab_id"] for t in fh.tabs(self.state)], ["w1:t1", "w2:t1"])
        self.ok("tab", "close", "w2:t1")
        self.assertEqual(
            [(c["what"], c.get("tab"), c["pane"], c["agent"]) for c in fh.closed(self.state)],
            [("pane", "w1:t1", "w1:p2", ""), ("pane", "w1:t2", "w1:p3", "orc-x7"), ("tab", "w1:t2", "", ""),
             ("pane", "w2:t1", "w2:p1", "orc-x9"), ("tab", "w2:t1", "", "")],
        )
        self.assertEqual(error_code(self.herdr("agent", "get", "orc-x9")), "agent_not_found")

    # 同一个对象两种写法

    def test_name_and_pane_are_the_same_target(self):
        self.build_world()
        self.ok("agent", "prompt", "orc-x7", "hi")
        self.ok("agent", "prompt", "w1:p3", "hi")
        prompts = [r for r in fh.load(self.state)["records"] if r["action"] == "prompt"]
        self.assertEqual(len(prompts), 2)
        self.assertEqual(prompts[0], prompts[1])
        self.assertEqual(fh.received(self.state, "orc-x7"), ["hi", "hi"])
        self.assertEqual(fh.received(self.state, "w1:p3"), ["hi", "hi"])

        self.ok("agent", "send-keys", "orc-x7", "down", "enter")
        self.assertEqual(fh.keys(self.state, "orc-x7"), ["down", "enter"])
        self.ok("agent", "send-keys", "w1:p3", "down enter")
        self.assertEqual(fh.keys(self.state, "orc-x7"), ["down", "enter", "down", "enter"])

        self.ok("pane", "run", "w1:p3", "make test")
        self.assertEqual(fh.commands_run(self.state, "orc-x7"), ["make test"])

    def test_records_follow_the_object_through_rename_and_close(self):
        self.build_world()
        self.ok("agent", "prompt", "w1:p1", "before")
        self.ok("agent", "send-keys", "w1:p1", "esc")
        self.ok("pane", "run", "w1:p1", "make before")
        self.ok("agent", "rename", "w1:p1", "orc-lead2")
        self.ok("agent", "prompt", "orc-lead2", "after")
        self.ok("agent", "send-keys", "orc-lead2", "enter")
        self.ok("pane", "run", "w1:p1", "make after")

        def asked_every_way():
            for who in ("orc-lead2", "orc-lead", "w1:p1"):
                self.assertEqual(fh.received(self.state, who), ["before", "after"], who)
                self.assertEqual(fh.keys(self.state, who), ["esc", "enter"], who)
                self.assertEqual(fh.commands_run(self.state, who), ["make before", "make after"], who)

        asked_every_way()
        # 关掉以后答案不变。
        self.ok("pane", "close", "w1:p1")
        asked_every_way()
        self.assertEqual(fh.received(self.state, "orc-x7"), [])

    def test_a_name_handed_to_another_pane_means_its_current_holder(self):
        self.build_world()
        fh.add_agent(self.state, "w1:p2", name="orc-next")
        self.ok("agent", "prompt", "orc-lead", "old-before")
        self.ok("agent", "rename", "w1:p1", "orc-lead-old")
        self.ok("agent", "rename", "w1:p2", "orc-lead")
        self.ok("agent", "prompt", "orc-lead", "to-new")
        self.ok("agent", "prompt", "orc-lead-old", "to-old-only")
        # orc-lead 现在是 w1:p2：名字离开 w1:p1 以后发给 w1:p1 的话不算它的。
        self.assertEqual(fh.received(self.state, "orc-lead"), ["to-new"])
        self.assertEqual(fh.received(self.state, "w1:p2"), ["to-new"])
        self.assertEqual(fh.received(self.state, "orc-lead-old"), ["old-before", "to-old-only"])
        self.assertEqual(fh.received(self.state, "w1:p1"), ["old-before", "to-old-only"])

    def test_a_name_given_later_still_finds_what_its_pane_ran_before(self):
        self.build_world()
        self.ok("pane", "run", "w1:p2", "export X=1")
        self.ok("agent", "start", "orc-x8", "--pane", "w1:p2", "--kind", "claude")
        # 跑命令时窗格上还没有 AI，记录里没有这个名字：只有按现在叫 orc-x8 的窗格去找才查得到。
        self.assertEqual(fh.commands_run(self.state, "orc-x8"), ["export X=1"])

    def test_blocked_agent_refuses_prompt(self):
        self.build_world()
        fh.set_status(self.state, "orc-x7", "blocked")
        done = self.herdr("agent", "prompt", "orc-x7", "hi")
        self.assertEqual((done.code, done.out, error_code(done)), (1, "", "agent_blocked"))
        self.assertEqual(fh.received(self.state, "orc-x7"), [])

    # agent wait

    def test_agent_wait_answers_at_once(self):
        self.build_world()
        fh.add_reaction(self.state, on="prompt", who="orc-x7", then=[{"status": "working"}])
        started = time.monotonic()
        self.ok("agent", "prompt", "orc-x7", "hi")

        done = self.herdr("agent", "wait", "orc-x7", "--until", "working", "--timeout", "60000")
        self.assertEqual(done.code, 0, done.err)
        self.assertEqual(len(done.out.splitlines()), 1)
        self.assertEqual(json.loads(done.out)["result"]["type"], "agent_info")

        done = self.herdr("agent", "wait", "orc-x7", "--until", "done", "--timeout", "60000")
        self.assertEqual((done.code, done.out, error_code(done)), (1, "", "timeout"))

        done = self.herdr("agent", "wait", "orc-x7", "--timeout", "60000")
        self.assertEqual((done.code, error_code(done)), (1, "timeout"))
        fh.set_status(self.state, "orc-x7", "idle")
        self.assertEqual(self.herdr("agent", "wait", "orc-x7", "--timeout", "60000").code, 0)

        done = self.herdr("agent", "wait", "orc-nobody", "--timeout", "60000")
        self.assertEqual((done.code, error_code(done)), (1, "agent_not_found"))
        self.assertLess(time.monotonic() - started, 2 * clock.SCALE)

    # 错误码能被产品代码认出

    def test_error_codes_are_read_by_product_code(self):
        self.build_world()
        done = self.herdr("agent", "get", "orc-nobody")
        self.assertEqual((done.code, done.out), (1, ""))
        self.assertEqual(_herdr._parse_herdr_error(done.err, done.code)[0], "这个 pane 里已经没有 agent 了")

        done = self.herdr("agent", "start", "orc-x8", "--pane", "w1:p3", "--kind", "claude")
        self.assertTrue(roles.is_agent_pane_busy(completed(done)))

        fh.add_failure(self.state, command="agent start", who="orc-x8", code="agent_name_in_use")
        done = self.herdr("agent", "start", "orc-x8", "--pane", "w1:p2", "--kind", "claude")
        self.assertEqual(done.code, 1)
        self.assertTrue(seat.duplicate_agent_name(completed(done)))
        self.assertEqual(error_code(self.herdr("agent", "get", "orc-x8")), "agent_not_found")

        fh.add_failure(self.state, command="agent start", who="orc-x6", code="agent_not_ready", apply=True,
                       times=1)
        done = self.herdr("agent", "start", "orc-x6", "--pane", "w1:p2", "--kind", "claude")
        self.assertEqual((done.code, error_code(done)), (1, "agent_not_ready"))
        self.assertEqual(self.ok_json("agent", "get", "orc-x6")["result"]["agent"]["agent_status"], "idle")

        done = self.herdr("agent", "start", "orc-x6", "--pane", "w1:p2", "--kind", "claude")
        self.assertEqual(error_code(done), "agent_name_taken")

        done = self.herdr("pane", "read", "orc-x7")
        self.assertEqual((done.code, done.out, error_code(done)), (1, "", "pane_not_found"))

        fh.set_down(self.state)
        done = self.herdr("agent", "list")
        self.assertEqual((done.code, done.out), (1, ""))
        self.assertEqual(_herdr._classify_error_kind(_herdr._parse_herdr_error(done.err, done.code)[1], None), "not_running")

    def test_failure_rule_prints_raw_output_and_expires(self):
        self.build_world()
        fh.add_failure(self.state, command="agent list", stdout="not json\n", exit=0, times=1)
        done = self.herdr("agent", "list")
        self.assertEqual((done.code, done.out, done.err), (0, "not json\n", ""))
        self.assertEqual(self.ok_json("agent", "list")["result"]["type"], "agent_list")

    def test_failure_rule_matches_the_nth_call(self):
        self.build_world()
        fh.add_failure(self.state, command="agent get", who="w1:p3", nth=2, code="agent_not_found")
        self.ok("agent", "get", "orc-x7")
        self.assertEqual(error_code(self.herdr("agent", "get", "orc-x7")), "agent_not_found")
        self.ok("agent", "get", "orc-x7")

    def test_failure_rule_limited_to_one_machine(self):
        self.build_two_machines()
        fh.add_failure(self.state, command="api snapshot", machine="m1", code="server_not_running")
        fh.add_failure(self.state, command="agent read", machine="", code="pane_not_found")

        self.assertEqual(error_code(self.herdr("--machine", "m1", "api", "snapshot")), "server_not_running")
        self.assertEqual(self.ok_json("api", "snapshot")["result"]["type"], "api_snapshot")
        self.assertEqual(error_code(self.herdr("agent", "read", "w1:p1")), "pane_not_found")
        self.assertEqual(self.ok("--machine", "m1", "agent", "read", "w1:p1", "--source", "visible").out,
                         "remote screen\n")

    def test_failure_rule_without_machine_hits_every_machine(self):
        self.build_two_machines()
        fh.add_failure(self.state, command="api snapshot", code="server_not_running")

        for argv in (("--machine", "m1", "api", "snapshot"), ("api", "snapshot")):
            done = self.herdr(*argv)
            self.assertEqual(done.code, 1, argv)
            self.assertEqual(error_code(done), "server_not_running", argv)

    # 反应

    def test_poll_reaction_steps_then_stays(self):
        self.build_world()
        fh.add_reaction(self.state, on="poll", who="orc-x7",
                        then=[{"status": "working"}, {"status": "working"}, {"status": "done"}])
        seen = [self.ok_json("agent", "get", "orc-x7")["result"]["agent"]["agent_status"] for _ in range(4)]
        self.assertEqual(seen, ["working", "working", "done", "done"])

    def test_exec_gets_the_prompt_before_the_answer(self):
        self.build_world()
        out = self.tmp / "exec-stdin"
        fh.add_reaction(self.state, on="prompt", who="w1:p3", then=[{"exec": [*WRITE_STDIN, out]}])
        self.ok("agent", "prompt", "orc-x7", "read the brief")
        self.assertEqual(out.read_text(), "read the brief")

    def test_reaction_for_a_name_not_started_yet(self):
        self.build_world()
        out = self.tmp / "seen-by-exec"
        fh.add_reaction(self.state, on="start", who="orc-x5", then=[{
            "status": "working", "screen": "booted",
            "exec": ["sh", "-c", f"herdr agent get orc-x5 > '{out}'"],
        }])
        self.ok("agent", "start", "orc-x5", "--pane", "w1:p2", "--kind", "claude")
        self.assertTrue(out.exists(), "start 反应的 exec 没跑")
        self.assertEqual(json.loads(out.read_text())["result"]["agent"]["agent_status"], "working")
        self.assertEqual(self.ok_json("agent", "get", "orc-x5")["result"]["agent"]["agent_status"], "working")
        self.assertEqual(self.ok("agent", "read", "orc-x5").out, "booted\n")

    def test_apply_failure_still_runs_the_start_reaction(self):
        self.build_world()
        out = self.tmp / "start-ran"
        fh.add_failure(self.state, command="agent start", who="orc-x6", code="agent_not_ready", apply=True)
        fh.add_reaction(self.state, on="start", who="orc-x6", then=[{"exec": [*WRITE_STDIN, out]}])
        done = self.herdr("agent", "start", "orc-x6", "--pane", "w1:p2", "--kind", "claude")
        self.assertEqual((done.code, error_code(done)), (1, "agent_not_ready"))
        self.assertEqual(self.ok_json("agent", "get", "orc-x6")["result"]["agent"]["pane_id"], "w1:p2")
        self.assertTrue(out.exists())

    def test_exec_runs_after_the_lock_is_released(self):
        self.build_world()
        fh.add_reaction(self.state, on="prompt", who="orc-x7", then=[{"exec": ["herdr", "agent", "get", "orc-x7"]}])
        done = self.herdr("agent", "prompt", "orc-x7", "hi", timeout=2 * clock.SCALE)
        self.assertEqual(done.code, 0, done.err)

    def test_exec_output_stays_out_of_the_answer(self):
        self.build_world()
        ran = self.tmp / "noisy-ran"
        noisy = ("import sys; open(sys.argv[1], 'w').write('ran'); "
                 "print('exec says hi'); print('exec warns', file=sys.stderr)")
        fh.add_reaction(self.state, on="poll", who="orc-x7", then=[{"exec": [sys.executable, "-c", noisy, ran]}])
        done = self.ok("agent", "get", "orc-x7")
        self.assertEqual(ran.read_text(), "ran")
        self.assertEqual(done.out.count("\n"), 1, done.out)
        self.assertEqual(json.loads(done.out)["result"]["agent"]["name"], "orc-x7")
        self.assertEqual(done.err, "")

    def test_send_keys_reaction_limited_to_one_key(self):
        self.build_world()
        fh.add_reaction(self.state, on="send-keys", who="orc-x7", key="enter", then=[{"status": "working"}])
        self.ok("agent", "send-keys", "orc-x7", "down")
        self.assertEqual(self.ok_json("agent", "get", "orc-x7")["result"]["agent"]["agent_status"], "idle")
        self.ok("agent", "send-keys", "orc-x7", "down", "enter")
        self.assertEqual(self.ok_json("agent", "get", "orc-x7")["result"]["agent"]["agent_status"], "working")

    # 远程

    def build_two_machines(self):
        """本机和 m1 各有一个 w1:p1；本机那个上面是 orc-x7，m1 那个上面是 orc-r7。"""
        s, d = self.state, self.directory("repo")
        fh.add_workspace(s, "w1", label="orc", cwd=d)
        fh.add_tab(s, "w1:t1", ws="w1", label="t")
        fh.add_pane(s, "w1:p1", tab="w1:t1", cwd=d, screens={"visible": "local screen"})
        fh.add_agent(s, "w1:p1", name="orc-x7")
        fh.add_machine(s, "m1")
        fh.add_workspace(s, "w1", label="orc", cwd=d, machine="m1")
        fh.add_tab(s, "w1:t1", ws="w1", label="t", machine="m1")
        fh.add_pane(s, "w1:p1", tab="w1:t1", cwd=d, screens={"visible": "remote screen"}, machine="m1")
        fh.add_agent(s, "w1:p1", name="orc-r7", machine="m1")
        return s

    def test_machine_prefix_reads_that_machine(self):
        s = self.build_two_machines()
        self.assertEqual(self.ok("--machine", "m1", "agent", "read", "w1:p1", "--source", "visible").out,
                         "remote screen\n")
        self.assertEqual(self.ok("--machine", "m1", "pane", "read", "w1:p1", "--source", "visible").out,
                         "remote screen\n")
        self.assertEqual(self.ok("agent", "read", "w1:p1", "--source", "visible").out, "local screen\n")
        listed = json.loads(self.ok("machine", "list", "--json").out)
        self.assertEqual([m["label"] for m in listed], ["m1"])
        self.assertEqual(set(listed[0]), MACHINE_KEYS)

        self.ok("--machine", "m1", "agent", "prompt", "w1:p1", "hi")
        prompt = [r for r in fh.load(s)["records"] if r["action"] == "prompt"]
        self.assertEqual([(r["machine"], r["agent"]) for r in prompt], [("m1", "orc-r7")])

        done = self.herdr("--machine", "m2", "agent", "list")
        self.assertEqual(done.code, 2)
        self.assertTrue(done.err.startswith("error: unknown machine"), done.err)

    def test_records_do_not_mix_machines(self):
        s = self.build_two_machines()
        self.ok("agent", "prompt", "w1:p1", "local-only")
        self.ok("--machine", "m1", "agent", "prompt", "w1:p1", "remote-only")
        self.ok("agent", "send-keys", "w1:p1", "esc")
        self.ok("--machine", "m1", "pane", "run", "w1:p1", "make remote")

        def asked_per_machine():
            # 同一个编号两台机器上都对得上：不指明机器就不答，免得两边的记录混在一起。
            for ask in (fh.received, fh.keys, fh.commands_run):
                with self.assertRaises(ValueError, msg=ask.__name__):
                    ask(s, "w1:p1")
            self.assertEqual(fh.received(s, "w1:p1", machine=""), ["local-only"])
            self.assertEqual(fh.received(s, "w1:p1", machine="m1"), ["remote-only"])
            self.assertEqual(fh.keys(s, "w1:p1", machine=""), ["esc"])
            self.assertEqual(fh.keys(s, "w1:p1", machine="m1"), [])
            self.assertEqual(fh.commands_run(s, "w1:p1", machine=""), [])
            self.assertEqual(fh.commands_run(s, "w1:p1", machine="m1"), ["make remote"])
            # 名字只在一台机器上有：不用指明。
            self.assertEqual(fh.received(s, "orc-x7"), ["local-only"])
            self.assertEqual(fh.received(s, "orc-r7"), ["remote-only"])
            self.assertEqual(fh.keys(s, "orc-r7"), [])
            self.assertEqual(fh.commands_run(s, "orc-x7"), [])

        asked_per_machine()
        # 两边都关掉以后答案不变。
        self.ok("pane", "close", "w1:p1")
        self.ok("--machine", "m1", "pane", "close", "w1:p1")
        asked_per_machine()

    # 不认识

    def test_unknown_commands_and_options(self):
        done = self.herdr("agent", "frob")
        self.assertEqual(done.code, 2)
        self.assertIn("unknown command: agent frob", done.err)
        done = self.herdr("tab", "create", "--wat")
        self.assertEqual(done.code, 2)
        self.assertIn("unknown command: tab create --wat", done.err)
        self.assertEqual(self.ok("--version").out, "herdr 0.9.5\n")

    def test_version_answers_while_down_and_obeys_failure_rules(self):
        fh.set_down(self.state)
        self.assertEqual(self.ok("--version").out, "herdr 0.9.5\n")
        done = self.herdr("status")
        self.assertEqual((done.code, done.out), (1, ""))
        self.assertEqual(_herdr._classify_error_kind(_herdr._parse_herdr_error(done.err, done.code)[1], None), "not_running")

        fh.add_failure(self.state, command="--version", stdout="herdr 0.9.4\n", exit=0, times=1)
        done = self.herdr("--version")
        self.assertEqual((done.code, done.out, done.err), (0, "herdr 0.9.4\n", ""))
        self.assertEqual(self.ok("--version").out, "herdr 0.9.5\n")

    # 进程号

    def test_pids_are_fake_or_registered_children(self):
        self.build_world()
        info = self.ok_json("pane", "process-info", "--pane", "w1:p1")["result"]["process_info"]
        self.assertGreater(info["shell_pid"], 4194304)

        state = fh.load(self.state)
        state["machines"][""]["panes"]["w1:p1"]["foreground_process_group_id"] = 4242
        self.state.write_text(json.dumps(state), encoding="utf-8")
        done = self.herdr("pane", "process-info", "--pane", "w1:p1")
        self.assertEqual(done.code, 2)
        self.assertIn("fake pid out of range", done.err)

        child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
        self.addCleanup(child.wait)
        self.addCleanup(child.stdin.close)
        with self.assertRaises(ValueError):
            fh.add_pane(self.state, "w1:p8", tab="w1:t1", cwd=self.tmp, shell_pid=child.pid)
        fh.add_live_process(self.state, child.pid)
        fh.add_pane(self.state, "w1:p8", tab="w1:t1", cwd=self.tmp, shell_pid=child.pid,
                    foreground=[(child.pid, "python3", ["python3", "-c", "pass"])])
        info = self.ok_json("pane", "process-info", "--pane", "w1:p8")["result"]["process_info"]
        self.assertEqual(info["shell_pid"], child.pid)
        self.assertEqual(set(info["foreground_processes"][0]), FOREGROUND_KEYS)

        with self.assertRaises(ValueError):
            fh.add_live_process(self.state, os.getppid())

    # 并发

    def test_concurrent_prompts_lose_nothing(self):
        self.build_world()
        results = [None] * 20

        def send(i):
            results[i] = self.herdr("agent", "prompt", "orc-x7", f"msg{i}")

        threads = [threading.Thread(target=send, args=(i,)) for i in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual([r.code for r in results], [0] * 20)
        self.assertEqual(sorted(fh.received(self.state, "orc-x7")), sorted(f"msg{i}" for i in range(20)))
        json.loads(self.state.read_text(encoding="utf-8"))

    # 守卫

    def test_installed_fake_passes_the_guard(self):
        self.build_world()
        script = "import subprocess,sys;sys.exit(subprocess.call(['herdr','agent','list'],stdout=subprocess.DEVNULL))"
        done = run([sys.executable, "-c", script], cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        log = Path(os.environ["ORCBOARD_FAKE_BIN_LOG"])
        self.assertEqual(log.read_text(encoding="utf-8") if log.exists() else "", "")


if __name__ == "__main__":
    unittest.main()
