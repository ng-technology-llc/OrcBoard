"""统一命令入口与 term 组只读命令的行为测试（#123）。"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from orc import entry
from orc.base.terminal import TerminalError
from tests.support import fake_hc as fhc
from tests.support import fake_herdr as fh
from tests.support import run
from tools.contract_check import Validator

REPO = Path(__file__).resolve().parent.parent
SCHEMAS_DIR = REPO / "docs" / "contract" / "schemas" / "commands"

ALPHA = "/srv/demo/alpha"
ALPHA_TOOLS = "/srv/demo/alpha/tools"
ALPHA_TREE = "/srv/demo/alpha-wt/x7"
BETA = "/srv/demo/beta"

SCREENS = {
    "visible": "x7 visible 1\nx7 visible 2\n",
    "recent": "x7 recent 1\nx7 recent 2\nx7 recent 3\n",
    "recent-unwrapped": "x7 unwrapped 1\n",
    "detection": "x7 detection 1\n",
}

CLAUDE_SHELL_PID = 4194315
CLAUDE_FRONT = [
    (4194316, "claude", ["claude", "--model", "sonnet"]),
    (4194317, "node", ["node", "app.js"]),
]
SHELL_SHELL_PID = 4194320


def load_validator(name: str) -> Validator:
    schema = json.loads((SCHEMAS_DIR / name).read_text(encoding="utf-8"))
    return Validator(schema, strict=True)


class EntryTermCliTest(unittest.TestCase):
    """经 run.orcboard(...) 与 fake_herdr 端到端验证入口与 term 只读词。"""

    def setUp(self) -> None:
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="entry-term-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.state = fh.new_world(self.tmp / "world" / "state.json")
        fh.install_fake_herdr(self.state)

        fh.add_workspace(self.state, "w1", label="alpha", cwd=ALPHA)
        fh.add_workspace(self.state, "w2", label="beta", cwd=BETA)
        fh.add_tab(self.state, "w1:t1", ws="w1", label="work")
        fh.add_tab(self.state, "w2:t1", ws="w2", label="")
        fh.add_pane(
            self.state,
            "w1:p1",
            tab="w1:t1",
            cwd=ALPHA,
            screen="x7 default\n",
            screens=SCREENS,
            shell_pid=CLAUDE_SHELL_PID,
            foreground=CLAUDE_FRONT,
        )
        fh.add_pane(
            self.state,
            "w1:p2",
            tab="w1:t1",
            cwd=ALPHA_TOOLS,
            screen="shell default\n",
            screens={"visible": "$ echo ok\nok\n"},
            shell_pid=SHELL_SHELL_PID,
        )
        fh.add_pane(
            self.state,
            "w2:p1",
            tab="w2:t1",
            cwd=BETA,
            screen="beta default\n",
            shell_pid=None,
        )
        fh.add_agent(
            self.state,
            "w1:p1",
            name="orc-x7",
            kind="claude",
            status="working",
            title="\x1b[1mclaude x7\x1b[0m",
            foreground_cwd=ALPHA_TREE,
            focused=True,
            completion_seq=3,
        )

    def assert_schema(self, schema_name: str, raw_stdout: str) -> dict:
        data = json.loads(raw_stdout)
        problems = load_validator(schema_name).validate(data)
        self.assertEqual(problems, [], f"{schema_name} 校验失败：{problems}")
        return data

    def test_list_json_includes_ai_and_no_ai_panes_and_validates_schema(self) -> None:
        done = run.orcboard("term", "list", "--json", cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        self.assertEqual(done.err, "")
        payload = self.assert_schema("term-list.schema.json", done.out)
        by_ref = {item["ref"]: item for item in payload["terms"]}
        self.assertEqual(sorted(by_ref), ["w1:p1", "w1:p2", "w2:p1"])
        self.assertEqual(
            by_ref["w1:p1"],
            {
                "ref": "w1:p1",
                "name": "orc-x7",
                "project": "alpha",
                "cwd": ALPHA_TREE,
                "pane_cwd": ALPHA,
                "status": "working",
                "kind": "claude",
                "session_id": None,
                "completion_seq": 3,
                "focused": True,
                "title": "claude x7",
                "machine": None,
                "group": "w1:t1",
                "group_name": "work",
                "group_size": 2,
            },
        )
        self.assertIsNone(by_ref["w1:p2"]["kind"])
        self.assertEqual(by_ref["w1:p2"]["name"], "work")
        self.assertEqual(by_ref["w2:p1"]["name"], "")

        filtered = run.orcboard("term", "list", "--project", "beta", "--json", cwd=self.tmp)
        self.assertEqual(filtered.code, 0, filtered.err)
        filtered_data = self.assert_schema("term-list.schema.json", filtered.out)
        self.assertEqual([item["ref"] for item in filtered_data["terms"]], ["w2:p1"])

        here_ok = run.orcboard(
            "term", "list", "--here", "--json", cwd=self.tmp, env={"HERDR_WORKSPACE_ID": "w1"}
        )
        self.assertEqual(here_ok.code, 0, here_ok.err)
        here_data = self.assert_schema("term-list.schema.json", here_ok.out)
        self.assertEqual([item["ref"] for item in here_data["terms"]], ["w1:p1", "w1:p2"])

        here_bad = run.orcboard("term", "list", "--here", "--json", cwd=self.tmp)
        self.assertEqual(here_bad.code, 2)
        self.assertTrue(here_bad.err.splitlines()[0].startswith("invalid: "), here_bad.err)
        err_data = self.assert_schema("term-error.schema.json", here_bad.out)
        self.assertEqual(err_data["error"]["code"], "invalid")

    def test_list_text_prints_tab_separated_lines_and_dash_for_empty(self) -> None:
        done = run.orcboard("term", "list", cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        self.assertEqual(done.err, "")
        lines = done.out.splitlines()
        self.assertEqual(
            lines,
            [
                "term: w1:p1\torc-x7\tclaude\tworking\talpha",
                "term: w1:p2\twork\t-\tunknown\talpha",
                "term: w2:p1\t-\t-\tunknown\tbeta",
            ],
        )

        empty = run.orcboard("term", "list", "--project", "nowhere", cwd=self.tmp)
        self.assertEqual(empty.code, 0, empty.err)
        self.assertEqual(empty.out, "")
        self.assertEqual(empty.err, "")

    def test_show_ai_prints_fields_foreground_and_validates_json(self) -> None:
        done = run.orcboard("term", "show", "orc-x7", cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        self.assertEqual(done.err, "")
        self.assertEqual(
            done.out.splitlines(),
            [
                "ref: w1:p1",
                "name: orc-x7",
                "kind: claude",
                "status: working",
                "project: alpha",
                f"cwd: {ALPHA_TREE}",
                "group: w1:t1",
                "group_size: 2",
                f"shell_pid: {CLAUDE_SHELL_PID}",
                "foreground: 4194316 claude",
                "foreground: 4194317 node",
            ],
        )
        self.assertNotIn("--model", done.out)
        self.assertNotIn("app.js", done.out)

        as_json = run.orcboard("term", "show", "orc-x7", "--json", cwd=self.tmp)
        self.assertEqual(as_json.code, 0, as_json.err)
        self.assertEqual(as_json.err, "")
        data = self.assert_schema("term-show.schema.json", as_json.out)
        self.assertEqual(
            data["processes"],
            {
                "shell_pid": CLAUDE_SHELL_PID,
                "foreground": [
                    {"pid": 4194316, "name": "claude"},
                    {"pid": 4194317, "name": "node"},
                ],
            },
        )
        self.assertEqual(data["term"]["ref"], "w1:p1")

        plain_text = run.orcboard("term", "show", "w2:p1", cwd=self.tmp)
        self.assertEqual(plain_text.code, 0, plain_text.err)
        self.assertIn("name: -", plain_text.out.splitlines())
        self.assertIn("kind: -", plain_text.out.splitlines())
        self.assertNotIn("foreground:", plain_text.out)

    def test_show_missing_target_returns_gone(self) -> None:
        done = run.orcboard("term", "show", "orc-nobody", cwd=self.tmp)
        self.assertEqual(done.code, 1)
        self.assertEqual(done.out, "")
        self.assertTrue(done.err.splitlines()[0].startswith("gone: "), done.err)
        self.assertIn("orc-nobody", done.err)

        as_json = run.orcboard("term", "show", "orc-nobody", "--json", cwd=self.tmp)
        self.assertEqual(as_json.code, 1)
        self.assertTrue(as_json.err.splitlines()[0].startswith("gone: "), as_json.err)
        err_data = self.assert_schema("term-error.schema.json", as_json.out)
        self.assertEqual(err_data["error"]["code"], "gone")

    def test_read_prints_exact_screen_and_validates_json(self) -> None:
        done = run.orcboard("term", "read", "w1:p1", "--source", "visible", cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        self.assertEqual(done.err, "")
        self.assertEqual(done.out, SCREENS["visible"])

        recent = run.orcboard(
            "term", "read", "orc-x7", "--source", "recent", "--lines", "2", cwd=self.tmp
        )
        self.assertEqual(recent.code, 0, recent.err)
        self.assertEqual(recent.out, "x7 recent 2\nx7 recent 3\n")

        as_json = run.orcboard(
            "term", "read", "w1:p1", "--source", "visible", "--json", cwd=self.tmp
        )
        self.assertEqual(as_json.code, 0, as_json.err)
        self.assertEqual(as_json.err, "")
        data = self.assert_schema("term-read.schema.json", as_json.out)
        self.assertEqual(data, {"ok": True, "text": SCREENS["visible"]})

        bad_lines = run.orcboard(
            "term", "read", "w1:p1", "--source", "visible", "--lines", "-1", "--json", cwd=self.tmp
        )
        self.assertEqual(bad_lines.code, 2)
        self.assertTrue(bad_lines.err.splitlines()[0].startswith("invalid: "), bad_lines.err)
        err_data = self.assert_schema("term-error.schema.json", bad_lines.out)
        self.assertEqual(err_data["error"]["code"], "invalid")

    def test_read_without_source_exits_two_with_usage_and_no_json(self) -> None:
        for extra in ((), ("--json",)):
            with self.subTest(extra=extra):
                done = run.orcboard("term", "read", "w1:p1", *extra, cwd=self.tmp)
                self.assertEqual(done.code, 2)
                self.assertEqual(done.out, "")
                self.assertTrue(done.err.splitlines()[0].startswith("usage: "), done.err)

        bad_flag = run.orcboard("term", "list", "--unknown-flag", "--json", cwd=self.tmp)
        self.assertEqual(bad_flag.code, 2)
        self.assertEqual(bad_flag.out, "")
        self.assertTrue(bad_flag.err.splitlines()[0].startswith("usage: "), bad_flag.err)

    def test_server_down_exits_five_with_not_running(self) -> None:
        fh.set_down(self.state)
        done = run.orcboard("term", "list", "--json", cwd=self.tmp)
        self.assertEqual(done.code, 5)
        self.assertTrue(done.err.splitlines()[0].startswith("not_running: "), done.err)
        err_data = self.assert_schema("term-error.schema.json", done.out)
        self.assertEqual(err_data["error"]["code"], "not_running")

    def test_failed_herdr_exits_five_with_error_schema(self) -> None:
        fh.add_failure(self.state, command="pane read", who="w1:p2", stderr="boom\n", exit=3)
        failed = run.orcboard(
            "term", "read", "w1:p2", "--source", "visible", "--json", cwd=self.tmp
        )
        self.assertEqual(failed.code, 5)
        self.assertTrue(failed.err.splitlines()[0].startswith("error: "), failed.err)
        failed_data = self.assert_schema("term-error.schema.json", failed.out)
        self.assertEqual(failed_data["error"]["code"], "error")

    def test_missing_or_unknown_word_is_usage_error_and_lists_words(self) -> None:
        for argv in (("term",), ("term", "nope"), ("term", "nope", "--json")):
            with self.subTest(argv=argv):
                done = run.orcboard(*argv, cwd=self.tmp)
                self.assertEqual(done.code, 2)
                self.assertEqual(done.out, "")
                lines = done.err.splitlines()
                self.assertGreaterEqual(len(lines), 2, done.err)
                self.assertTrue(lines[0].startswith("usage: "), done.err)
                for word in ("list", "show", "read"):
                    self.assertIn(word, lines[1])

    def test_legacy_commands_stay_intact_and_help_lists_term(self) -> None:
        done = run.orcboard("--help", cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        self.assertEqual(done.err, "")
        lines = done.out.splitlines()
        self.assertTrue(any("orcboard lead <project>" in line for line in lines), done.out)
        self.assertTrue(any("orcboard term " in line for line in lines), done.out)

        unknown_legacy = run.orcboard("nope", cwd=self.tmp)
        self.assertEqual(unknown_legacy.code, 2)
        self.assertIn("orcboard lead <project>", unknown_legacy.out)

        lead_usage = run.orcboard("lead", cwd=self.tmp)
        self.assertEqual(lead_usage.code, 2)
        self.assertIn("用法：orcboard lead <project> [--hc | --backend <hc|herdr>]", lead_usage.out)

        lead_conflict = run.orcboard("lead", "alpha", "--hc", "--backend", "herdr", cwd=self.tmp)
        self.assertEqual(lead_conflict.code, 2)
        self.assertIn("orcboard lead <project>", lead_conflict.out + lead_conflict.err)


class EntryErrorMappingTest(unittest.TestCase):
    """核对 from_terminal_error 对全部 8 种 TerminalError 及表外种类的退出码。"""

    def test_from_terminal_error_maps_all_kinds_and_unknown_to_tool(self) -> None:
        expected = {
            "invalid": 2,
            "unsupported": 2,
            "gone": 1,
            "readonly": 3,
            "missing": 5,
            "not_running": 5,
            "timeout": 5,
            "error": 5,
            "unmapped_kind": 5,
        }
        error_validator = load_validator("term-error.schema.json")
        for kind, want_code in expected.items():
            with self.subTest(kind=kind):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = entry.from_terminal_error(TerminalError("boom", kind=kind), json_mode=True)
                self.assertEqual(code, want_code)
                self.assertTrue(err.getvalue().splitlines()[0].startswith(f"{kind}: "))
                payload = json.loads(out.getvalue())
                self.assertEqual(payload, {"ok": False, "error": {"code": kind, "message": "boom"}})
                if kind != "unmapped_kind":
                    self.assertEqual(error_validator.validate(payload), [])


class HcEntryTermTest(unittest.TestCase):
    """hc 终端在 `orc term` 只读与关停入口下的行为（#243）。"""

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="entry-hc-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        herdr_state = fh.new_world(self.tmp / "herdr-state.json")
        fh.install_fake_herdr(herdr_state)
        self.hc = self.tmp / "hc-state.json"
        fhc.init_state(self.hc)
        fhc.install_fake_hc(self.hc)
        fhc.add_terminal(
            self.hc,
            ALPHA,
            tid="t1b",
            name="orc-c1",
            template="claude",
            status="idle",
            screen="hc term line\n",
        )

    def test_orc_term_list_read_close_and_focus_on_hc(self):
        listed = run.orcboard("term", "list", "--project", "alpha", "--json", cwd=self.tmp)
        self.assertEqual(listed.code, 0, listed.err)
        refs = [item["ref"] for item in json.loads(listed.out)["terms"]]
        self.assertEqual(refs, ["t1b"])

        shown = run.orcboard("term", "show", "t1b", "--json", cwd=self.tmp)
        self.assertEqual(shown.code, 0, shown.err)
        self.assertEqual(json.loads(shown.out)["term"]["ref"], "t1b")

        got = run.orcboard("term", "read", "t1b", "--source", "visible", "--json", cwd=self.tmp)
        self.assertEqual(got.code, 0, got.err)
        self.assertEqual(json.loads(got.out)["text"], "hc term line\n")

        sent = run.orcboard("term", "send", "t1b", "hello", "--json", cwd=self.tmp)
        self.assertEqual(sent.code, 0, sent.err)
        self.assertEqual(json.loads(sent.out)["ok"], True)
        self.assertEqual(fhc.received(self.hc, "t1b"), ["hello"])

        closed = run.orcboard("term", "close", "t1b", "--json", cwd=self.tmp)
        self.assertEqual(closed.code, 0, closed.err)
        self.assertEqual(json.loads(closed.out), {"ok": True, "target": "t1b"})


if __name__ == "__main__":
    unittest.main()
