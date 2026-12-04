"""term 组四个动手词（send、keys、wait、close）的端到端行为测试（#124）。"""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
