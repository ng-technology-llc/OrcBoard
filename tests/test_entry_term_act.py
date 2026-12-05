"""term 组四个动手词（send、keys、wait、close）的端到端行为测试（#124）。"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import fake_hc as fhc
from tests.support import fake_herdr as fh
from tests.support import run
from tools.contract_check import Validator

REPO = Path(__file__).resolve().parent.parent
SCHEMAS_DIR = REPO / "docs" / "contract" / "schemas" / "commands"

ALPHA = "/srv/demo/alpha"
BETA = "/srv/demo/beta"


def load_validator(name: str) -> Validator:
    schema = json.loads((SCHEMAS_DIR / name).read_text(encoding="utf-8"))
    return Validator(schema, strict=True)


class EntryTermActCliTest(unittest.TestCase):
    """只经 run.orcboard(...) 与 fake_herdr 验证 term send|keys|wait|close。"""

    def setUp(self) -> None:
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="entry-term-act-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.state = fh.new_world(self.tmp / "world" / "state.json")
        self.fake_dir = fh.install_fake_herdr(self.state)

        fh.add_workspace(self.state, "w1", label="alpha", cwd=ALPHA)
        fh.add_workspace(self.state, "w2", label="beta", cwd=BETA)
        fh.add_tab(self.state, "w1:t1", ws="w1", label="work")
        fh.add_tab(self.state, "w2:t1", ws="w2", label="review")
        fh.add_pane(self.state, "w1:p1", tab="w1:t1", cwd=ALPHA, screen="x7 screen\n")
        fh.add_pane(self.state, "w1:p2", tab="w1:t1", cwd=ALPHA, screen="$ \n")
        fh.add_pane(self.state, "w2:p1", tab="w2:t1", cwd=BETA, screen="r7 screen\n")
        fh.add_agent(self.state, "w1:p1", name="orc-x7", kind="claude", status="working", focused=True)
        fh.add_agent(self.state, "w2:p1", name="orc-r7", kind="codex", status="idle")

    def assert_schema(self, schema_name: str, raw_stdout: str) -> dict:
        data = json.loads(raw_stdout)
        problems = load_validator(schema_name).validate(data)
        self.assertEqual(problems, [], f"{schema_name} 校验失败：{problems}")
        return data

    def test_send_delivers_exact_text_and_validates_ack_json(self) -> None:
        done = run.orcboard("term", "send", "orc-r7", "请继续下一步", cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        self.assertEqual(done.err, "")
        self.assertEqual(done.out, "sent: orc-r7\n")
        self.assertEqual(fh.received(self.state, "orc-r7"), ["请继续下一步"])

        as_json = run.orcboard("term", "send", "orc-r7", "第二句", "--json", cwd=self.tmp)
        self.assertEqual(as_json.code, 0, as_json.err)
        self.assertEqual(as_json.err, "")
        payload = self.assert_schema("term-ack.schema.json", as_json.out)
        self.assertEqual(payload, {"ok": True, "target": "orc-r7"})
        self.assertEqual(fh.received(self.state, "orc-r7"), ["请继续下一步", "第二句"])

    def test_send_leading_dash_requires_double_dash_and_delivers(self) -> None:
        done = run.orcboard("term", "send", "orc-r7", "--", "- 先做 A", cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        self.assertEqual(done.err, "")
        self.assertEqual(done.out, "sent: orc-r7\n")
        self.assertEqual(fh.received(self.state, "orc-r7"), ["- 先做 A"])

        dash_opt = run.orcboard("term", "send", "orc-r7", "--", "-c", cwd=self.tmp)
        self.assertEqual(dash_opt.code, 0, dash_opt.err)
        self.assertEqual(fh.received(self.state, "orc-r7"), ["- 先做 A", "-c"])

        without_sep = run.orcboard("term", "send", "orc-r7", "-c", "--json", cwd=self.tmp)
        self.assertEqual(without_sep.code, 2)
        self.assertEqual(without_sep.out, "")
        self.assertTrue(without_sep.err.splitlines()[0].startswith("usage: "), without_sep.err)
        self.assertEqual(fh.received(self.state, "orc-r7"), ["- 先做 A", "-c"])

    def test_send_usage_error_does_not_echo_the_text(self) -> None:
        for args in (("orc-r7", "-x7-unsent-note"), ("orc-r7", "first", "x7-unsent-note")):
            done = run.orcboard("term", "send", *args, cwd=self.tmp)
            self.assertEqual(done.code, 2)
            self.assertEqual(done.out, "")
            self.assertTrue(done.err.splitlines()[0].startswith("usage: "), done.err)
            self.assertNotIn("x7-unsent-note", done.err)
        self.assertEqual(fh.received(self.state, "orc-r7"), [])

    def test_send_blank_text_exits_two_with_invalid_and_delivers_nothing(self) -> None:
        done = run.orcboard("term", "send", "orc-r7", "   ", cwd=self.tmp)
        self.assertEqual(done.code, 2)
        self.assertEqual(done.out, "")
        self.assertTrue(done.err.splitlines()[0].startswith("invalid: "), done.err)
        self.assertEqual(fh.received(self.state, "orc-r7"), [])

        as_json = run.orcboard("term", "send", "orc-r7", "   ", "--json", cwd=self.tmp)
        self.assertEqual(as_json.code, 2)
        self.assertTrue(as_json.err.splitlines()[0].startswith("invalid: "), as_json.err)
        err_data = self.assert_schema("term-error.schema.json", as_json.out)
        self.assertEqual(err_data["error"]["code"], "invalid")
        self.assertEqual(fh.received(self.state, "orc-r7"), [])

    def test_send_confirm_exits_zero_when_working_and_five_on_timeout(self) -> None:
        fh.add_reaction(self.state, on="prompt", who="orc-r7", then=[{"status": "working"}])
        ok = run.orcboard(
            "term", "send", "orc-r7", "开始执行", "--confirm", "--timeout", "2", cwd=self.tmp
        )
        self.assertEqual(ok.code, 0, ok.err)
        self.assertEqual(ok.err, "")
        self.assertEqual(ok.out, "sent: orc-r7\n")
        self.assertEqual(fh.received(self.state, "orc-r7"), ["开始执行"])

        fh.set_status(self.state, "orc-r7", "idle")
        timed_out = run.orcboard(
            "term", "send", "orc-r7", "再催一次", "--confirm", "--timeout", "2", "--json", cwd=self.tmp
        )
        self.assertEqual(timed_out.code, 5)
        self.assertTrue(timed_out.err.splitlines()[0].startswith("timeout: "), timed_out.err)
        err_data = self.assert_schema("term-error.schema.json", timed_out.out)
        self.assertEqual(err_data["error"]["code"], "timeout")
        self.assertNotIn("再催一次", timed_out.err)
        self.assertNotIn("再催一次", timed_out.out)

    def test_send_failure_does_not_leak_sent_text_in_error_output(self) -> None:
        shim_dir = self.tmp / "shim-herdr"
        shim_dir.mkdir()
        shim = shim_dir / "herdr"
        fake_herdr = self.fake_dir / "herdr"
        shim.write_text(
            "\n".join([
                f"#!{sys.executable}",
                "import json, os, sys",
                "args = sys.argv[1:]",
                "if args[:2] == ['agent', 'prompt']:",
                '    sys.stderr.write(json.dumps({"error": {"code": "internal_error", "message": " ".join(args)}}, ensure_ascii=False) + "\\n")',
                "    sys.exit(1)",
                f"os.execv({str(fake_herdr)!r}, [{str(fake_herdr)!r}, *args])",
                "",
            ]),
            encoding="utf-8",
        )
        shim.chmod(0o755)
        spoken = "示例句子 x7 不应出现在报错里"
        failed = run.orcboard(
            "term", "send", "orc-r7", spoken, "--json", cwd=self.tmp, path_first=[shim_dir]
        )
        self.assertEqual(failed.code, 5)
        self.assertTrue(failed.err.splitlines()[0].startswith("error: "), failed.err)
        self.assertNotIn(spoken, failed.err)
        self.assertNotIn(spoken, failed.out)
        self.assertIn("<text>", failed.err)
        err_data = self.assert_schema("term-error.schema.json", failed.out)
        self.assertEqual(err_data["error"]["code"], "error")
        self.assertIn("<text>", err_data["error"]["message"])

    def test_keys_sends_all_keys_in_order_and_validates_ack_json(self) -> None:
        done = run.orcboard("term", "keys", "orc-r7", "down", "enter", cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        self.assertEqual(done.err, "")
        self.assertEqual(done.out, "pressed: orc-r7 down enter\n")
        self.assertEqual(fh.keys(self.state, "orc-r7"), ["down", "enter"])

        as_json = run.orcboard("term", "keys", "orc-r7", "esc", "--json", cwd=self.tmp)
        self.assertEqual(as_json.code, 0, as_json.err)
        self.assertEqual(as_json.err, "")
        payload = self.assert_schema("term-ack.schema.json", as_json.out)
        self.assertEqual(payload, {"ok": True, "target": "orc-r7"})
        self.assertEqual(fh.keys(self.state, "orc-r7"), ["down", "enter", "esc"])

        missing_key = run.orcboard("term", "keys", "orc-r7", "--json", cwd=self.tmp)
        self.assertEqual(missing_key.code, 2)
        self.assertEqual(missing_key.out, "")
        self.assertTrue(missing_key.err.splitlines()[0].startswith("usage: "), missing_key.err)

    def test_wait_returns_status_and_validates_wait_json(self) -> None:
        done = run.orcboard("term", "wait", "orc-r7", "--timeout", "2", cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        self.assertEqual(done.err, "")
        self.assertEqual(done.out, "status: idle\n")

        as_json = run.orcboard("term", "wait", "orc-r7", "--timeout", "2", "--json", cwd=self.tmp)
        self.assertEqual(as_json.code, 0, as_json.err)
        self.assertEqual(as_json.err, "")
        payload = self.assert_schema("term-wait.schema.json", as_json.out)
        self.assertEqual(payload, {"ok": True, "status": "idle"})

        fh.add_reaction(self.state, on="poll", who="orc-x7", then=[{"status": "done"}])
        multi = run.orcboard(
            "term", "wait", "orc-x7", "--timeout", "2", "--until", "blocked", "--until", "done", cwd=self.tmp
        )
        self.assertEqual(multi.code, 0, multi.err)
        self.assertEqual(multi.out, "status: done\n")

    def test_wait_timeout_exits_one_with_timeout_error(self) -> None:
        done = run.orcboard(
            "term", "wait", "orc-x7", "--until", "done", "--timeout", "1", cwd=self.tmp
        )
        self.assertEqual(done.code, 1)
        self.assertEqual(done.out, "")
        self.assertTrue(done.err.splitlines()[0].startswith("timeout: "), done.err)
        self.assertIn("等了 1 秒", done.err)
        self.assertIn("done", done.err)

        half_sec = run.orcboard(
            "term", "wait", "orc-x7", "--until", "done", "--timeout", "0.5", cwd=self.tmp
        )
        self.assertEqual(half_sec.code, 1)
        self.assertIn("等了 0.5 秒", half_sec.err)

        as_json = run.orcboard(
            "term", "wait", "orc-x7", "--until", "done", "--timeout", "1", "--json", cwd=self.tmp
        )
        self.assertEqual(as_json.code, 1)
        self.assertTrue(as_json.err.splitlines()[0].startswith("timeout: "), as_json.err)
        err_data = self.assert_schema("term-error.schema.json", as_json.out)
        self.assertEqual(err_data["error"]["code"], "timeout")

        no_timeout = run.orcboard("term", "wait", "orc-x7", "--json", cwd=self.tmp)
        self.assertEqual(no_timeout.code, 2)
        self.assertEqual(no_timeout.out, "")
        self.assertTrue(no_timeout.err.splitlines()[0].startswith("usage: "), no_timeout.err)

    def test_close_single_pane_tab_and_whole_group(self) -> None:
        done = run.orcboard("term", "close", "w2:p1", cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        self.assertEqual(done.err, "")
        self.assertEqual(done.out, "closed: w2:p1\n")
        closed = fh.closed(self.state)
        self.assertTrue(any(item["what"] == "tab" and item["tab"] == "w2:t1" for item in closed), closed)

        only_pane = run.orcboard("term", "close", "w1:p2", "--json", cwd=self.tmp)
        self.assertEqual(only_pane.code, 0, only_pane.err)
        payload = self.assert_schema("term-ack.schema.json", only_pane.out)
        self.assertEqual(payload, {"ok": True, "target": "w1:p2"})
        world = fh.load(self.state)["machines"][""]
        self.assertIn("w1:p1", world["panes"])
        self.assertNotIn("w1:p2", world["panes"])

        fh.add_pane(self.state, "w1:p3", tab="w1:t1", cwd=ALPHA, screen="$ \n")
        whole = run.orcboard("term", "close", "w1:p1", "--whole-group", cwd=self.tmp)
        self.assertEqual(whole.code, 0, whole.err)
        self.assertEqual(whole.out, "closed: w1:p1\n")
        world_after = fh.load(self.state)["machines"][""]
        self.assertNotIn("w1:t1", world_after["tabs"])
        self.assertEqual(world_after["panes"], {})

    def test_close_missing_target_exits_one_with_gone_and_closes_nothing(self) -> None:
        done = run.orcboard("term", "close", "w9:p9", cwd=self.tmp)
        self.assertEqual(done.code, 1)
        self.assertEqual(done.out, "")
        self.assertTrue(done.err.splitlines()[0].startswith("gone: "), done.err)
        self.assertEqual(fh.closed(self.state), [])

        as_json = run.orcboard("term", "close", "w9:p9", "--json", cwd=self.tmp)
        self.assertEqual(as_json.code, 1)
        self.assertTrue(as_json.err.splitlines()[0].startswith("gone: "), as_json.err)
        err_data = self.assert_schema("term-error.schema.json", as_json.out)
        self.assertEqual(err_data["error"]["code"], "gone")
        self.assertEqual(fh.closed(self.state), [])

    def test_invalid_timeout_and_server_down_map_to_expected_exit_codes(self) -> None:
        bad_send_timeout = run.orcboard(
            "term", "send", "orc-r7", "不会发出", "--timeout", "-1", "--json", cwd=self.tmp
        )
        self.assertEqual(bad_send_timeout.code, 2)
        self.assertTrue(bad_send_timeout.err.splitlines()[0].startswith("invalid: "), bad_send_timeout.err)
        self.assertEqual(fh.received(self.state, "orc-r7"), [])

        bad_key = run.orcboard("term", "keys", "orc-r7", "down enter", "--json", cwd=self.tmp)
        self.assertEqual(bad_key.code, 2)
        self.assertTrue(bad_key.err.splitlines()[0].startswith("invalid: "), bad_key.err)
        self.assertEqual(fh.keys(self.state, "orc-r7"), [])

        bad_timeout = run.orcboard(
            "term", "wait", "orc-r7", "--timeout", "-1", "--json", cwd=self.tmp
        )
        self.assertEqual(bad_timeout.code, 2)
        self.assertTrue(bad_timeout.err.splitlines()[0].startswith("invalid: "), bad_timeout.err)
        err_data = self.assert_schema("term-error.schema.json", bad_timeout.out)
        self.assertEqual(err_data["error"]["code"], "invalid")

        unknown = run.orcboard("term", "nope", cwd=self.tmp)
        self.assertEqual(unknown.code, 2)
        lines = unknown.err.splitlines()
        self.assertGreaterEqual(len(lines), 2, unknown.err)
        for word in ("send", "keys", "wait", "close"):
            self.assertIn(word, lines[1])

        fh.set_down(self.state)
        down = run.orcboard("term", "wait", "orc-r7", "--timeout", "1", "--json", cwd=self.tmp)
        self.assertEqual(down.code, 5)
        self.assertTrue(down.err.splitlines()[0].startswith("not_running: "), down.err)
        down_data = self.assert_schema("term-error.schema.json", down.out)
        self.assertEqual(down_data["error"]["code"], "not_running")


_CLOSE_TAB_ON_RUN = """\
import json, os, subprocess, sys
with open(os.environ["ORCBOARD_FAKE_HERDR_STATE"], encoding="utf-8") as handle:
    tabs = json.load(handle)["machines"][""]["tabs"]
for tab_id, tab in tabs.items():
    if tab["label"] == sys.argv[2]:
        subprocess.run([sys.executable, "-I", sys.argv[1], "tab", "close", tab_id], check=True)
"""


class EntryTermOpenCliTest(unittest.TestCase):
    """只经 run.orcboard(...) 与 fake_herdr 验证 term open 及其错误与回滚。"""

    def setUp(self) -> None:
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="entry-term-open-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.tree = self.tmp / "tree"
        self.tree.mkdir()
        self.state = fh.new_world(self.tmp / "world" / "state.json")
        fh.install_fake_herdr(self.state)

        fh.add_workspace(self.state, "w1", label="alpha", cwd=ALPHA)
        fh.add_workspace(self.state, "w2", label="beta", cwd=BETA)
        fh.add_tab(self.state, "w1:t1", ws="w1", label="work")
        fh.add_tab(self.state, "w2:t1", ws="w2", label="review")
        fh.add_pane(self.state, "w1:p1", tab="w1:t1", cwd=ALPHA, screen="x7 screen\n")
        fh.add_pane(self.state, "w1:p2", tab="w1:t1", cwd=ALPHA, screen="$ \n")
        fh.add_pane(self.state, "w2:p1", tab="w2:t1", cwd=BETA, screen="r7 screen\n")
        fh.add_agent(self.state, "w1:p1", name="orc-x7", kind="claude", status="working", focused=True)
        fh.add_agent(self.state, "w2:p1", name="orc-r7", kind="codex", status="idle")

    def assert_schema(self, schema_name: str, raw_stdout: str) -> dict:
        data = json.loads(raw_stdout)
        problems = load_validator(schema_name).validate(data)
        self.assertEqual(problems, [], f"{schema_name} 校验失败：{problems}")
        return data

    def _world(self) -> dict:
        return fh.load(self.state)["machines"][""]

    def _calls(self) -> list[list[str]]:
        log = self.state.parent / "calls.jsonl"
        if not log.exists():
            return []
        return [json.loads(line)["argv"] for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _assert_initial_world(self) -> None:
        world = self._world()
        self.assertEqual(sorted(world["workspaces"]), ["w1", "w2"])
        self.assertEqual(sorted(world["tabs"]), ["w1:t1", "w2:t1"])
        self.assertEqual(sorted(world["panes"]), ["w1:p1", "w1:p2", "w2:p1"])
        self.assertEqual(
            {pane: agent["name"] for pane, agent in world["agents"].items()},
            {"w1:p1": "orc-x7", "w2:p1": "orc-r7"},
        )

    def test_term_usage_lists_open_and_existing_words(self) -> None:
        for argv in (("term",), ("term", "nope")):
            with self.subTest(argv=argv):
                done = run.orcboard(*argv, cwd=self.tmp)
                self.assertEqual(done.code, 2)
                self.assertEqual(done.out, "")
                lines = done.err.splitlines()
                self.assertGreaterEqual(len(lines), 2, done.err)
                self.assertTrue(lines[0].startswith("usage: "), done.err)
                for word in ("list", "show", "read", "send", "keys", "wait", "close", "open"):
                    self.assertIn(word, lines[1])

    def test_open_text_shell_by_project_respects_place_and_keeps_focus(self) -> None:
        # 即使当前环境变量在 w1，传 --project beta 也必须开在 beta（w2）里。
        done = run.orcboard(
            "term",
            "open",
            "ab-c1",
            "--cwd",
            str(self.tree),
            "--project",
            "beta",
            cwd=self.tmp,
            env={"HERDR_WORKSPACE_ID": "w1"},
        )
        self.assertEqual(done.code, 0, done.err)
        self.assertEqual(done.err, "")

        world = self._world()
        new_panes = sorted(set(world["panes"]) - {"w1:p1", "w1:p2", "w2:p1"})
        self.assertEqual(len(new_panes), 1, world["panes"])
        new_pane = new_panes[0]
        self.assertEqual(done.out, f"opened: {new_pane}\n")

        self.assertEqual([(t["label"], t["cwd"]) for t in fh.tabs(self.state, ws="w2")], [
            ("review", BETA),
            ("ab-c1", str(self.tree)),
        ])
        self.assertEqual([(t["label"], t["cwd"]) for t in fh.tabs(self.state, ws="w1")], [
            ("work", ALPHA),
        ])
        self.assertEqual(fh.focused(self.state), "w1:p1")
        self.assertEqual(fh.commands_run(self.state, new_pane), [])
        self.assertNotIn(new_pane, world["agents"])

        # 未设置 HERDR_WORKSPACE_ID 时，--project 也能正常工作。
        second = run.orcboard(
            "term",
            "open",
            "ab-c3",
            "--cwd",
            str(self.tree),
            "--project",
            "alpha",
            cwd=self.tmp,
        )
        self.assertEqual(second.code, 0, second.err)
        self.assertEqual(
            [(t["label"], t["cwd"]) for t in fh.tabs(self.state, ws="w1")],
            [("work", ALPHA), ("ab-c3", str(self.tree))],
        )

    def test_open_here_json_with_title_prelude_and_focus(self) -> None:
        done = run.orcboard(
            "term",
            "open",
            "ab-c2",
            "--cwd",
            str(self.tree),
            "--here",
            "--prelude",
            "export DEMO=1",
            "--focus",
            "--title",
            "custom-tab",
            "--json",
            cwd=self.tmp,
            env={"HERDR_WORKSPACE_ID": "w2"},
        )
        self.assertEqual(done.code, 0, done.err)
        self.assertEqual(done.err, "")
        payload = self.assert_schema("term-open.schema.json", done.out)

        world = self._world()
        new_panes = sorted(set(world["panes"]) - {"w1:p1", "w1:p2", "w2:p1"})
        self.assertEqual(len(new_panes), 1)
        new_pane = new_panes[0]
        new_tab = world["panes"][new_pane]["tab"]
        self.assertEqual(
            payload,
            {
                "ok": True,
                "term": {
                    "ref": new_pane,
                    "name": "custom-tab",
                    "project": "beta",
                    "cwd": str(self.tree),
                    "pane_cwd": str(self.tree),
                    "status": "unknown",
                    "kind": None,
                    "session_id": None,
                    "completion_seq": None,
                    "focused": True,
                    "title": "",
                    "machine": None,
                    "group": new_tab,
                    "group_name": "custom-tab",
                    "group_size": 1,
                },
            },
        )
        self.assertEqual(fh.focused(self.state), new_pane)
        self.assertEqual(fh.commands_run(self.state, new_pane), ["export DEMO=1"])
        self.assertNotIn(new_pane, world["agents"])

    def test_open_kind_without_double_dash_and_with_dash_args(self) -> None:
        # 给了 --kind 但未带 --：必须传 argv=[] 以启动 AI（不能传 argv=None）。
        bare_ai = run.orcboard(
            "term",
            "open",
            "ai-bare",
            "--cwd",
            str(self.tree),
            "--project",
            "alpha",
            "--kind",
            "claude",
            "--json",
            cwd=self.tmp,
        )
        self.assertEqual(bare_ai.code, 0, bare_ai.err)
        self.assertEqual(bare_ai.err, "")
        bare_payload = self.assert_schema("term-open.schema.json", bare_ai.out)

        world = self._world()
        new_pane = bare_payload["term"]["ref"]
        self.assertIn(new_pane, world["agents"])
        agent = world["agents"][new_pane]
        self.assertEqual((agent["name"], agent["kind"], agent["args"]), ("ai-bare", "claude", []))
        self.assertEqual(bare_payload["term"]["kind"], "claude")
        self.assertEqual(bare_payload["term"]["name"], "ai-bare")
        self.assertEqual(bare_payload["term"]["status"], "idle")

        start_calls = [c for c in self._calls() if c[:2] == ["agent", "start"]]
        self.assertEqual(len(start_calls), 1)
        self.assertEqual(start_calls[0][start_calls[0].index("--timeout") + 1], "30000")

        # 带 -- 与以 - 开头参数，并带自定义 --timeout。
        with_args = run.orcboard(
            "term",
            "open",
            "ai-args",
            "--cwd",
            str(self.tree),
            "--project",
            "alpha",
            "--kind",
            "claude",
            "--timeout",
            "45",
            "--",
            "--model",
            "opus",
            "-c",
            cwd=self.tmp,
        )
        self.assertEqual(with_args.code, 0, with_args.err)
        self.assertEqual(with_args.err, "")

        world2 = self._world()
        args_pane = next(p for p, a in world2["agents"].items() if a["name"] == "ai-args")
        self.assertEqual(with_args.out, f"opened: {args_pane}\n")
        self.assertEqual(world2["agents"][args_pane]["args"], ["--model", "opus", "-c"])
        start_calls2 = [c for c in self._calls() if c[:2] == ["agent", "start"]]
        self.assertEqual(len(start_calls2), 2)
        self.assertEqual(start_calls2[1][start_calls2[1].index("--timeout") + 1], "45000")

        # -- 后的 --json 必须作为被启动命令的参数，而不是 term open 的输出开关。
        json_arg = run.orcboard(
            "term",
            "open",
            "ai-json-arg",
            "--cwd",
            str(self.tree),
            "--project",
            "alpha",
            "--kind",
            "claude",
            "--",
            "--json",
            cwd=self.tmp,
        )
        self.assertEqual(json_arg.code, 0, json_arg.err)
        world3 = self._world()
        json_pane = next(p for p, a in world3["agents"].items() if a["name"] == "ai-json-arg")
        self.assertEqual(json_arg.out, f"opened: {json_pane}\n")
        self.assertEqual(world3["agents"][json_pane]["args"], ["--json"])

    def test_open_command_after_double_dash_and_empty_command_invalid(self) -> None:
        done = run.orcboard(
            "term",
            "open",
            "cmd-runner",
            "--cwd",
            str(self.tree),
            "--project",
            "alpha",
            "--prelude",
            "export PRE=1",
            "--",
            "python3",
            "-c",
            "print(1)",
            cwd=self.tmp,
        )
        self.assertEqual(done.code, 0, done.err)
        self.assertEqual(done.err, "")

        world = self._world()
        new_panes = sorted(set(world["panes"]) - {"w1:p1", "w1:p2", "w2:p1"})
        self.assertEqual(len(new_panes), 1)
        new_pane = new_panes[0]
        self.assertEqual(done.out, f"opened: {new_pane}\n")
        self.assertEqual(
            fh.commands_run(self.state, new_pane),
            ["export PRE=1", "python3 -c 'print(1)'"],
        )
        self.assertNotIn(new_pane, world["agents"])

        # 未给 --kind 但写了空 --：底座报 invalid，退出码 2，不建新标签页。
        empty_cmd = run.orcboard(
            "term",
            "open",
            "cmd-empty",
            "--cwd",
            str(self.tree),
            "--project",
            "alpha",
            "--json",
            "--",
            cwd=self.tmp,
        )
        self.assertEqual(empty_cmd.code, 2)
        self.assertTrue(empty_cmd.err.splitlines()[0].startswith("invalid: "), empty_cmd.err)
        err_data = self.assert_schema("term-error.schema.json", empty_cmd.out)
        self.assertEqual(err_data["error"]["code"], "invalid")
        self.assertEqual(len(self._world()["panes"]), 4)

    def test_open_usage_errors_and_invalid_inputs(self) -> None:
        # 缺 --here/--project、两者互斥、缺必填参数或多余位置参数，即使带 --json 也只输出 usage: 到 stderr，stdout 为空。
        usage_cases = [
            ("missing place text", ("ab-c1", "--cwd", str(self.tree))),
            ("missing place json", ("ab-c1", "--cwd", str(self.tree), "--json")),
            ("both here and project text", ("ab-c1", "--cwd", str(self.tree), "--here", "--project", "alpha")),
            ("both here and project json", ("ab-c1", "--cwd", str(self.tree), "--here", "--project", "alpha", "--json")),
            ("missing name json", ("--cwd", str(self.tree), "--project", "alpha", "--json")),
            ("missing cwd json", ("ab-c1", "--project", "alpha", "--json")),
            ("extra positional without --", ("ab-c1", "--cwd", str(self.tree), "--project", "alpha", "echo", "--json")),
            ("unknown flag", ("ab-c1", "--cwd", str(self.tree), "--project", "alpha", "--nope", "--json")),
            ("non-numeric timeout", ("ab-c1", "--cwd", str(self.tree), "--project", "alpha", "--timeout", "abc", "--json")),
        ]
        for label, cli_args in usage_cases:
            with self.subTest(label=label):
                done = run.orcboard("term", "open", *cli_args, cwd=self.tmp)
                self.assertEqual(done.code, 2)
                self.assertEqual(done.out, "")
                self.assertTrue(done.err.splitlines()[0].startswith("usage: "), done.err)
                self.assertIn("orcboard term open", done.err)
        self._assert_initial_world()
        self.assertEqual(fh.closed(self.state), [])

        # --here 未设置 HERDR_WORKSPACE_ID：经底座报 invalid，退出码 2。
        for extra in ((), ("--json",)):
            with self.subTest(here_missing_env=extra):
                done = run.orcboard(
                    "term", "open", "ab-c1", "--cwd", str(self.tree), "--here", *extra, cwd=self.tmp
                )
                self.assertEqual(done.code, 2)
                self.assertTrue(done.err.splitlines()[0].startswith("invalid: "), done.err)
                if extra:
                    err_data = self.assert_schema("term-error.schema.json", done.out)
                    self.assertEqual(err_data["error"]["code"], "invalid")
                else:
                    self.assertEqual(done.out, "")

        # 其余参数内容不合法（如空 cwd、负 timeout、非法 name、空 project）：返回 invalid（退出 2）。
        invalid_cases = [
            ("empty cwd", ("ab-c1", "--cwd", "", "--project", "alpha", "--json")),
            ("negative timeout", ("ab-c1", "--cwd", str(self.tree), "--project", "alpha", "--timeout", "-1", "--json")),
            ("invalid name", ("BadName", "--cwd", str(self.tree), "--project", "alpha", "--json")),
            ("empty project", ("ab-c1", "--cwd", str(self.tree), "--project", "", "--json")),
        ]
        for label, cli_args in invalid_cases:
            with self.subTest(label=label):
                done = run.orcboard("term", "open", *cli_args, cwd=self.tmp)
                self.assertEqual(done.code, 2)
                self.assertTrue(done.err.splitlines()[0].startswith("invalid: "), done.err)
                err_data = self.assert_schema("term-error.schema.json", done.out)
                self.assertEqual(err_data["error"]["code"], "invalid")
        self._assert_initial_world()
        self.assertEqual(fh.closed(self.state), [])

    def test_open_failures_rollback_readonly_gone_and_server_down(self) -> None:
        # 1. 下层 agent start 报错（如别处同名 AI orc-r7 已占）：映射为 error（退出 5）且回滚关掉半截标签页。
        taken = run.orcboard(
            "term",
            "open",
            "orc-r7",
            "--cwd",
            str(self.tree),
            "--project",
            "alpha",
            "--kind",
            "claude",
            "--json",
            cwd=self.tmp,
        )
        self.assertEqual(taken.code, 5)
        self.assertTrue(taken.err.splitlines()[0].startswith("error: "), taken.err)
        err_data = self.assert_schema("term-error.schema.json", taken.out)
        self.assertEqual(err_data["error"]["code"], "error")
        self._assert_initial_world()
        closed_tabs = [item["tab"] for item in fh.closed(self.state) if item["what"] == "tab"]
        self.assertEqual(len(closed_tabs), 1)
        self.assertNotIn(closed_tabs[0], ("w1:t1", "w2:t1"))

        # 2. --prelude 执行失败：同样回滚不留半截标签页。
        fh.add_failure(self.state, command="pane run", code="pane_not_ready", times=1)
        prelude_fail = run.orcboard(
            "term",
            "open",
            "ab-pre",
            "--cwd",
            str(self.tree),
            "--project",
            "alpha",
            "--prelude",
            "export FAIL=1",
            "--json",
            cwd=self.tmp,
        )
        self.assertEqual(prelude_fail.code, 5)
        self.assertTrue(prelude_fail.err.splitlines()[0].startswith("error: "), prelude_fail.err)
        err_pre = self.assert_schema("term-error.schema.json", prelude_fail.out)
        self.assertEqual(err_pre["error"]["code"], "error")
        self._assert_initial_world()
        self.assertEqual(len([item for item in fh.closed(self.state) if item["what"] == "tab"]), 2)

        # 3. 刚打开的标签页在回读前消失：返回 gone（退出 1）。
        closer = [sys.executable, "-I", "-c", _CLOSE_TAB_ON_RUN, fh.__file__, "ab-gone"]
        fh.add_reaction(self.state, on="run", who=None, then=[{"exec": closer}])
        gone = run.orcboard(
            "term",
            "open",
            "ab-gone",
            "--cwd",
            str(self.tree),
            "--project",
            "alpha",
            "--json",
            "--",
            "sleep",
            "1",
            cwd=self.tmp,
        )
        self.assertEqual(gone.code, 1)
        self.assertTrue(gone.err.splitlines()[0].startswith("gone: "), gone.err)
        err_gone = self.assert_schema("term-error.schema.json", gone.out)
        self.assertEqual(err_gone["error"]["code"], "gone")
        self._assert_initial_world()

        # 4. 只读模式由底座统一拦截，直接返回 readonly（退出 3）。
        ro = run.orcboard(
            "term",
            "open",
            "ab-ro",
            "--cwd",
            str(self.tree),
            "--project",
            "alpha",
            cwd=self.tmp,
            env={"ORCBOARD_READONLY": "1"},
        )
        self.assertEqual(ro.code, 3)
        self.assertTrue(ro.err.splitlines()[0].startswith("readonly: "), ro.err)
        self._assert_initial_world()

        # 5. herdr 服务未启动：返回 not_running（退出 5）。
        fh.set_down(self.state)
        down = run.orcboard(
            "term",
            "open",
            "ab-down",
            "--cwd",
            str(self.tree),
            "--project",
            "alpha",
            "--json",
            cwd=self.tmp,
        )
        self.assertEqual(down.code, 5)
        self.assertTrue(down.err.splitlines()[0].startswith("not_running: "), down.err)
        err_down = self.assert_schema("term-error.schema.json", down.out)
        self.assertEqual(err_down["error"]["code"], "not_running")
        self._assert_initial_world()

    def test_open_usage_error_does_not_echo_command_or_arg_values(self) -> None:
        unsent_arg = "x7-unopened-note"
        echo_cases = [
            ("forgot -- before command", ("ab-c1", "--cwd", str(self.tree), "--project", "alpha", "echo", unsent_arg)),
            (
                "forgot -- before ai flag",
                ("ab-c1", "--cwd", str(self.tree), "--project", "alpha", "--kind", "claude", "--append-system-prompt", unsent_arg),
            ),
            ("explicit arg on boolean flag", ("ab-c1", "--cwd", str(self.tree), "--project", "alpha", f"--focus={unsent_arg}")),
            (
                "forgot -- with json flag",
                ("ab-c1", "--cwd", str(self.tree), "--project", "alpha", "--kind", "claude", "--append-system-prompt", unsent_arg, "--json"),
            ),
            ("bad timeout value", ("ab-c1", "--cwd", str(self.tree), "--project", "alpha", "--timeout", unsent_arg)),
        ]
        for label, cli_args in echo_cases:
            with self.subTest(label=label):
                done = run.orcboard("term", "open", *cli_args, cwd=self.tmp)
                self.assertEqual(done.code, 2)
                self.assertEqual(done.out, "")
                lines = done.err.splitlines()
                self.assertGreaterEqual(len(lines), 2, done.err)
                self.assertTrue(lines[0].startswith("usage: "), done.err)
                self.assertIn("orcboard term open", done.err)
                self.assertIn("--", lines[-1])
                self.assertNotIn(unsent_arg, done.err)
                self.assertNotIn(unsent_arg, done.out)
                self.assertNotIn("--append-system-prompt", done.err)
        self._assert_initial_world()
        self.assertEqual(fh.closed(self.state), [])
        self.assertEqual(self._calls(), [])

        # term open --help 的用法行包含 [-- <命令> [<参数>…]]，与契约文档一致。
        help_res = run.orcboard("term", "open", "--help", cwd=self.tmp)
        self.assertEqual(help_res.code, 0, help_res.err)
        self.assertEqual(help_res.err, "")
        self.assertIn("[-- <命令> [<参数>…]]", help_res.out.splitlines()[0])

        # send 的不回显错误提示保持一字不变。
        send_err = run.orcboard("term", "send", "orc-r7", "first", unsent_arg, cwd=self.tmp)
        self.assertEqual(send_err.code, 2)
        self.assertEqual(send_err.out, "")
        self.assertNotIn(unsent_arg, send_err.err)
        self.assertEqual(
            send_err.err.splitlines()[-1],
            "orcboard term send: error: 参数不对（以 - 开头的话先写 -- 再写话）",
        )

    def test_open_rejects_whitespace_and_newline_cwd(self) -> None:
        cases = [
            ("whitespace cwd text", ("ab-c1", "--cwd", "   ", "--project", "alpha")),
            ("whitespace cwd json", ("ab-c1", "--cwd", " \t ", "--project", "alpha", "--json")),
            ("newline cwd text", ("ab-c1", "--cwd", f"{self.tree}\nbad", "--project", "alpha")),
            ("newline cwd json", ("ab-c1", "--cwd", f"{self.tree}\nbad", "--project", "alpha", "--json")),
            ("cr cwd json", ("ab-c1", "--cwd", f"{self.tree}\rbad", "--project", "alpha", "--json")),
        ]
        for label, cli_args in cases:
            with self.subTest(label=label):
                done = run.orcboard("term", "open", *cli_args, cwd=self.tmp)
                self.assertEqual(done.code, 2)
                self.assertTrue(done.err.splitlines()[0].startswith("invalid: "), done.err)
                if "--json" in cli_args:
                    err_data = self.assert_schema("term-error.schema.json", done.out)
                    self.assertEqual(err_data["error"]["code"], "invalid")
                else:
                    self.assertEqual(done.out, "")
        self._assert_initial_world()
        self.assertEqual(fh.closed(self.state), [])
        self.assertEqual(self._calls(), [])


class EntryTermHcActCliTest(unittest.TestCase):
    """经 run.orcboard(...) 与 fake_hc 验证 hc 端的 term open/send/keys/wait/close。"""

    def setUp(self) -> None:
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="entry-term-hc-act-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.tree = self.tmp / "tree"
        self.tree.mkdir()
        self.hc = self.tmp / "hc" / "state.json"
        fhc.init_state(self.hc)
        fhc.install_fake_hc(self.hc)
        fhc.add_terminal(
            self.hc,
            ALPHA,
            tid="t1b",
            name="orc-c1",
            template="claude",
            status="done",
            labels={"orc.project": "alpha", "orc.kind": "claude"},
        )
        fhc.add_terminal(
            self.hc,
            ALPHA,
            tid="t2b",
            name="orc-c2",
            template="claude",
            status="blocked",
            labels={"orc.project": "alpha", "orc.kind": "claude"},
        )

    assert_schema = EntryTermActCliTest.assert_schema

    def test_hc_term_open_unmanaged_and_no_env_and_prelude_behavior(self) -> None:
        done = run.orcboard(
            "term",
            "open",
            "ab-hc1",
            "--cwd",
            str(self.tree),
            "--project",
            "alpha",
            "--kind",
            "claude",
            "--json",
            "--",
            "--model",
            "x",
            cwd=self.tmp,
        )
        self.assertEqual(done.code, 0, done.err)
        payload = self.assert_schema("term-open.schema.json", done.out)
        ref = payload["term"]["ref"]
        labels = fhc.labels_of(self.hc, ref)
        self.assertNotIn("orc.managed", labels)
        self.assertEqual(labels["orc.project"], "alpha")
        self.assertEqual(labels["orc.kind"], "claude")
        self.assertEqual(fhc.env_of(self.hc, ref), {})
        rec = fhc.launched(self.hc)[-1]
        self.assertTrue(rec["no_parent"])
        self.assertEqual(rec["argv"], ["claude", "--model", "x"])

        with_pre = run.orcboard(
            "term",
            "open",
            "ab-hc2",
            "--cwd",
            str(self.tree),
            "--project",
            "alpha",
            "--prelude",
            "export DEMO=1",
            "--json",
            "--",
            "sleep",
            "5",
            cwd=self.tmp,
        )
        self.assertEqual(with_pre.code, 0, with_pre.err)
        self.assertEqual(fhc.launched(self.hc)[-1]["argv"][:2], ["sh", "-lc"])

    def test_hc_term_send_keys_wait_and_close(self) -> None:
        # done 状态不加 --if idle 照样送入。
        sent = run.orcboard("term", "send", "t1b", "continue", "--json", cwd=self.tmp)
        self.assertEqual(sent.code, 0, sent.err)
        self.assert_schema("term-ack.schema.json", sent.out)
        self.assertEqual(fhc.received(self.hc, "t1b"), ["continue"])

        # blocked 未带 --force 拒送并保留错误。
        blocked = run.orcboard("term", "send", "t2b", "hi", "--json", cwd=self.tmp)
        self.assertNotEqual(blocked.code, 0)
        self.assertEqual(fhc.received(self.hc, "t2b"), [])

        # confirm 轮询直到 working，超时退 5。
        fhc.add_reaction(self.hc, on="poll", who="t1b", then=[{"status": "working"}])
        conf = run.orcboard("term", "send", "t1b", "go", "--confirm", "--timeout", "1", "--json", cwd=self.tmp)
        self.assertEqual(conf.code, 0, conf.err)
        self.assert_schema("term-ack.schema.json", conf.out)

        keys = run.orcboard("term", "keys", "t1b", "down", "enter", "--json", cwd=self.tmp)
        self.assertEqual(keys.code, 0, keys.err)
        self.assert_schema("term-ack.schema.json", keys.out)
        self.assertEqual(fhc.keys(self.hc, "t1b"), ["down", "enter"])

        fhc.add_reaction(self.hc, on="poll", who="t1b", then=[{"status": "done"}])
        fhc.set_status(self.hc, "t1b", "working")
        fhc.add_reaction(self.hc, on="wait", who="t1b", then=[{"status": "done"}])
        waited = run.orcboard("term", "wait", "t1b", "--until", "done", "--timeout", "1", "--json", cwd=self.tmp)
        self.assertEqual(waited.code, 0, waited.err)
        wdata = self.assert_schema("term-wait.schema.json", waited.out)
        self.assertEqual(wdata["status"], "done")

        closed = run.orcboard("term", "close", "t1b", "--json", cwd=self.tmp)
        self.assertEqual(closed.code, 0, closed.err)
        self.assertEqual(json.loads(closed.out), {"ok": True, "target": "t1b"})
        self.assertEqual([r["address"] for r in fhc.killed(self.hc)], ["t1b"])
        self.assertEqual([r["address"] for r in fhc.removed(self.hc)], ["t1b"])


if __name__ == "__main__":
    unittest.main()
