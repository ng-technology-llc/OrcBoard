"""三个 Claude Code 钩子经底座 `terminal.current_ref()` 取窗格，`doctor.check_herdr` 经 `terminal.health()`（#209）。"""

import contextlib
import http.server
import importlib.util
import io
import json
import os
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import readonly
from orc.base import github, terminal
from tests.support import fake_hc, run

ROOT = Path(__file__).resolve().parent.parent
HOOKS = ROOT / "tools" / "hooks"
PANE_VAR = "HERDR_PANE_ID"
WAIT = 30

ASK_EVENT = json.dumps({"tool_name": "AskUserQuestion", "tool_input": {"questions": [{"question": "continue?"}]}})
LIVE_EVENT = json.dumps({"hook_event_name": "Stop", "session_id": "s1"})
STREAM_EVENT = json.dumps({"hook_event_name": "MessageDisplay", "delta": "hi", "index": 0, "final": True})
HOOK_CASES = (
    ("ask_card_hook.py", ("-I",), ASK_EVENT),
    ("live_event_hook.py", ("-I",), LIVE_EVENT),
    ("stream_hook.py", ("-I", "-S"), STREAM_EVENT),
)

# 钩子可能 fork：多给它一根管道，连 fork 出的子进程也退出后才读到结尾，「没发请求」才有定论。
WAIT_FOR_TREE = """
import os, subprocess, sys
r, w = os.pipe()
hook = subprocess.Popen([sys.executable, *sys.argv[1:]], pass_fds=(w,))
os.close(w)
code = hook.wait()
os.read(r, 1)
sys.exit(code)
"""

# 只走父进程那一支：fork 换成假的，退出前报告父进程加载过哪些模块。
PARENT_ONLY = """
import os, sys
forks = []
real_exit = os._exit
def report(code):
    names = ("json", "http.client", "orc.base.terminal", "pathlib")
    loaded = ",".join(name for name in names if name in sys.modules)
    os.write(1, ("forks=%d loaded=%s" % (len(forks), loaded)).encode())
    real_exit(code)
os.fork = lambda: forks.append(1) or 12345
os._exit = report
path = sys.argv[1]
with open(path, "rb") as f:
    source = f.read()
exec(compile(source, path, "exec"), {"__name__": "__main__", "__file__": path})
"""


class _Board(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.requests = []
        self.received = threading.Event()


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.requests.append((self.path, self.headers.get("X-Herdr-Pane"), body))
        self.server.received.set()
        reply = b'{"track": false}'
        with contextlib.suppress(OSError):  # 钩子超时先走了
            self.send_response(200)
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

    def log_message(self, *args):
        pass


def run_hook(script, flags, stdin, port, pane):
    env = {"ORCBOARD_URL": f"http://127.0.0.1:{port}"}
    if pane is not None:
        env[PANE_VAR] = pane
    return run.run([sys.executable, "-c", WAIT_FOR_TREE, *flags, script], cwd=script.parent, env=env, stdin=stdin)


class HookPaneTest(unittest.TestCase):
    def start_board(self):
        board = _Board()
        thread = threading.Thread(target=board.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(board.server_close)
        self.addCleanup(board.shutdown)
        return board

    def send(self, script, flags, stdin, pane):
        board = self.start_board()
        done = run_hook(script, flags, stdin, board.server_address[1], pane)
        self.assertEqual((done.code, done.out, done.err), (0, "", ""))
        self.assertTrue(board.received.wait(WAIT), f"{script.name} 没有发请求")
        return board.requests

    def assert_silent(self, script, flags, stdin, pane):
        """看板端口只监听不接收：钩子连过就一定排在队里，不靠等多久来判断。"""
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(8)
            done = run_hook(script, flags, stdin, listener.getsockname()[1], pane)
            self.assertEqual((done.code, done.out, done.err), (0, "", ""))
            self.assertEqual(select.select([listener], [], [], 0)[0], [], f"{script.name} 连了看板")

    def test_no_pane_or_blank_pane_exits_quietly_without_request(self):
        for name, flags, stdin in HOOK_CASES:
            for pane in (None, "", "   "):
                with self.subTest(hook=name, pane=pane):
                    self.assert_silent(HOOKS / name, flags, stdin, pane)

    def test_ask_card_hook_registers_with_stripped_pane(self):
        requests = self.send(HOOKS / "ask_card_hook.py", ("-I",), ASK_EVENT, "  w1:p1  ")
        self.assertEqual([(path, header, body["pane"]) for path, header, body in requests],
                         [("/api/hook/ask", None, "w1:p1")])

    def test_event_hooks_post_stripped_pane_header(self):
        for name, flags, stdin in HOOK_CASES[1:]:
            with self.subTest(hook=name):
                requests = self.send(HOOKS / name, flags, stdin, "  w1:p1  ")
                self.assertEqual([(path, header) for path, header, _ in requests], [("/api/hook/event", "w1:p1")])

    def fake_checkout(self, name, ref):
        """把钩子拷进一个临时检出，那里的底座 `current_ref()` 固定回 `ref`。"""
        tmp = tempfile.TemporaryDirectory(prefix="hook-base-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "orc" / "base").mkdir(parents=True)
        (root / "orc" / "__init__.py").write_text("", encoding="utf-8")
        (root / "orc" / "base" / "__init__.py").write_text("", encoding="utf-8")
        (root / "orc" / "base" / "terminal.py").write_text(
            f"def current_ref():\n    return {ref!r}\n", encoding="utf-8")
        (root / "tools" / "hooks").mkdir(parents=True)
        return Path(shutil.copy2(HOOKS / name, root / "tools" / "hooks" / name))

    def test_pane_comes_from_base_not_from_environment(self):
        for name, flags, stdin in HOOK_CASES:
            with self.subTest(hook=name, base="stub:p9"):
                _, header, body = self.send(self.fake_checkout(name, "stub:p9"), flags, stdin, None)[0]
                self.assertEqual(header or body.get("pane"), "stub:p9")
            with self.subTest(hook=name, base=None):
                self.assert_silent(self.fake_checkout(name, None), flags, stdin, "w1:p1")

    def test_stream_parent_forks_without_loading_json_http_or_base(self):
        for pane in (None, "w1:p1"):
            with self.subTest(pane=pane):
                env = {} if pane is None else {PANE_VAR: pane}
                done = run.run([sys.executable, "-I", "-S", "-c", PARENT_ONLY, HOOKS / "stream_hook.py"],
                               cwd=ROOT, env=env, stdin=STREAM_EVENT)
                self.assertEqual((done.code, done.out, done.err), (0, "forks=1 loaded=", ""))


def load_doctor():
    spec = importlib.util.spec_from_file_location("doctor_herdr_under_test", ROOT / "tools" / "doctor.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


doctor = load_doctor()


def which_herdr(name):
    return "/fake/bin/herdr" if name == "herdr" else None


def lines_for(version, server_ok, detail):
    results = doctor.check_herdr(which_herdr, health_fn=lambda: terminal.Health(version, server_ok, detail))
    return [result.line() for result in results]


class DoctorHerdrTest(unittest.TestCase):
    def test_herdr_not_on_path_is_missing_with_platform_hint(self):
        def health_fn():
            raise AssertionError("没装 herdr 时不该查底座")

        for platform, hint in (("darwin", "没在 PATH 上；装 herdr"), ("linux", "不在 PATH 上；按 https://herdr.dev")):
            with self.subTest(platform=platform):
                results = doctor.check_herdr(lambda name: None, None, platform, health_fn=health_fn)
                self.assertEqual([(r.status, r.name) for r in results], [("missing", "herdr")])
                self.assertIn(hint, results[0].detail)

    def test_base_import_error_is_missing(self):
        with mock.patch.dict(sys.modules, {"orc.base": None, "orc.base.terminal": None}):
            results = doctor.check_herdr(which_herdr)
        self.assertEqual([r.line() for r in results], ["missing: herdr — 底座导入失败，无法检查 herdr"])

    def test_terminal_helper_inserts_repo_root_once(self):
        root = str(ROOT)
        with mock.patch.object(sys, "path", [entry for entry in sys.path if entry != root]):
            self.assertIs(doctor._terminal(), terminal)
            self.assertIs(doctor._terminal(), terminal)
            self.assertEqual(sys.path.count(root), 1)

    def test_no_version_under_readonly_warns_only(self):
        self.assertEqual(lines_for(None, False, "readonly"), ["warn: herdr — 只读开关开着，没有查 herdr 版本和服务"])

    def test_no_version_otherwise_is_missing(self):
        for detail in ("missing", "timeout", "error", ""):
            with self.subTest(detail=detail):
                lines = lines_for(None, detail == "", detail)
                self.assertEqual(len(lines), 1)
                self.assertTrue(lines[0].startswith("missing: herdr — "), lines[0])
                self.assertIn("0.9.5", lines[0])

    def test_old_version_is_missing(self):
        self.assertEqual(lines_for("0.9.4", True, ""),
                         ["missing: herdr — 0.9.4 太旧，需要 0.9.5 以上；运行 herdr update"])

    def test_new_enough_version_with_server_is_ok(self):
        self.assertEqual(lines_for("0.9.5", True, ""),
                         ["ok: herdr — 0.9.5", "ok: herdr server — herdr status 连上了"])

    def test_server_unchecked_under_readonly_warns(self):
        self.assertEqual(lines_for("0.10.0", False, "readonly"),
                         ["ok: herdr — 0.10.0", "warn: herdr server — 只读开关开着，没有查 herdr 服务"])

    def test_server_down_is_missing(self):
        for detail, shown in (("not_running", "not_running"), ("error", "error"), ("", "连不上")):
            with self.subTest(detail=detail):
                self.assertEqual(lines_for("0.9.5", False, detail), [
                    "ok: herdr — 0.9.5",
                    f"missing: herdr server — herdr status 失败（{shown}），连不上服务；"
                    "先启动 Herdr（docs/setup.md 第 1 步）",
                ])

    def test_default_health_uses_base_and_respects_readonly(self):
        with mock.patch.object(readonly, "ENABLED", True), contextlib.redirect_stdout(io.StringIO()):
            results = doctor.check_herdr(which_herdr)
        self.assertEqual([r.line() for r in results], ["warn: herdr — 只读开关开着，没有查 herdr 版本和服务"])

    def test_check_all_does_not_run_herdr_through_runner(self):
        commands = []

        def runner(cmd):
            commands.append([str(part) for part in cmd])
            return subprocess.CompletedProcess(cmd, 1, "", "")

        with tempfile.TemporaryDirectory(prefix="doctor-herdr-") as tmp:
            home, repo = Path(tmp) / "home", Path(tmp) / "repo"
            home.mkdir()
            repo.mkdir()
            with mock.patch.object(readonly, "ENABLED", True), contextlib.redirect_stdout(io.StringIO()):
                results = doctor.check_all(
                    home=home, repo=repo, which_fn=which_herdr, runner=runner, python=sys.executable,
                    version_info=(3, 12, 0), quiet_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1),
                    http_get=lambda *args, **kwargs: None, platform="linux")

        self.assertEqual([r.line() for r in results if r.name.startswith("herdr")],
                         ["warn: herdr — 只读开关开着，没有查 herdr 版本和服务"])
        self.assertEqual([cmd for cmd in commands if cmd[0].endswith("herdr")], [])

    def test_hooks_accept_hc_terminal_id_and_doctor_accepts_hc_only_or_dual(self):
        self.addCleanup(run.clear_fakes)
        with tempfile.TemporaryDirectory(prefix="doctor-hc-") as tmp:
            hc_state = Path(tmp) / "hc-state.json"
            fake_hc.init_state(hc_state)
            fake_hc.install_fake_hc(hc_state)
            terminal._reset_hc_cooldown()
            real_which = shutil.which
            with mock.patch.dict(os.environ, run.fake_env()), \
                 mock.patch("shutil.which", side_effect=lambda cmd, *a, **kw: None if cmd == "herdr" else real_which(cmd, *a, **kw)):
                results = doctor.check_herdr(lambda name: "/fake/bin/hc" if name == "hc" else None)
                self.assertEqual([r.line() for r in results], [
                    "ok: hc — 0.1.23",
                    "ok: hc server — hc server status 连上了",
                ])

                fake_hc.set_down(hc_state, True)
                results_down = doctor.check_herdr(lambda name: "/fake/bin/hc" if name == "hc" else None)
                self.assertEqual(results_down[0].line(), "ok: hc — 0.1.23")
                self.assertEqual((results_down[1].status, results_down[1].name), ("missing", "hc server"))

                with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t1b"}):
                    results_dual_down = doctor.check_herdr(
                        lambda name: f"/fake/bin/{name}" if name in ("herdr", "hc") else None,
                        health_fn=lambda: terminal.Health("0.1.23", False, "not_running"),
                    )
                    self.assertEqual(results_dual_down[0].line(), "ok: hc — 0.1.23")
                    self.assertEqual((results_dual_down[1].status, results_dual_down[1].name), ("missing", "hc server"))

                with mock.patch.object(readonly, "ENABLED", True), contextlib.redirect_stdout(io.StringIO()):
                    results_ro = doctor.check_herdr(lambda name: "/fake/bin/hc" if name == "hc" else None)
                self.assertEqual([r.line() for r in results_ro], ["warn: hc — 只读开关开着，没有查 hc 版本和服务"])

        for name, flags, stdin in HOOK_CASES:
            with self.subTest(hook=name):
                board = _Board()
                thread = threading.Thread(target=board.serve_forever, daemon=True)
                thread.start()
                self.addCleanup(board.server_close)
                self.addCleanup(board.shutdown)
                script = HOOKS / name
                done = run.run(
                    [sys.executable, "-c", WAIT_FOR_TREE, *flags, str(script)],
                    cwd=script.parent,
                    env={"ORCBOARD_URL": f"http://127.0.0.1:{board.server_address[1]}", "HC_TERMINAL_ID": "t1b"},
                    stdin=stdin,
                )
                self.assertEqual((done.code, done.out, done.err), (0, "", ""))
                self.assertTrue(board.received.wait(WAIT), f"{script.name} 没有发请求")
                _, header, body = board.requests[-1]
                self.assertEqual(header or body.get("pane"), "t1b")


class DoctorHcSkillGateTest(unittest.TestCase):
    @staticmethod
    def _load_doctor():
        spec = importlib.util.spec_from_file_location(
            "doctor_hc_skill_under_test",
            Path(__file__).resolve().parents[1] / "tools" / "doctor.py",
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_hc_base_skips_herdr_skill_gate_while_active_herdr_checks_multi_root(self):
        doctor = self._load_doctor()
        with tempfile.TemporaryDirectory(prefix="doctor-hc-skill-") as tmp:
            root = Path(tmp)
            home = root / "home"
            repo = root / "repo"
            home.mkdir()
            repo.mkdir()
            hc_state = root / "hc-state.json"
            fake_hc.init_state(hc_state)
            fake_hc.install_fake_hc(hc_state)
            self.addCleanup(run.clear_fakes)
            with mock.patch.object(readonly, "ENABLED", True):
                hc_results = doctor.check_all(
                    home=home,
                    repo=repo,
                    which_fn=lambda name: "/fake/bin/hc" if name == "hc" else None,
                    runner=lambda cmd: subprocess.CompletedProcess(cmd, 1, "", ""),
                    python=sys.executable,
                    version_info=(3, 12, 0),
                    quiet_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", ""),
                    http_get=lambda *a, **kw: None,
                    platform="linux",
                    env={"HOME": str(home)},
                )
            self.assertFalse(any(r.name == "skill herdr" for r in hc_results))

            herdr_missing = doctor.check_skills(home, repo=repo, env={"HOME": str(home)}, herdr_active=True)
            herdr_row = next(r for r in herdr_missing if r.name == "skill herdr")
            self.assertEqual(herdr_row.status, "warn")

            codex_herdr = home / ".codex" / "skills" / "herdr" / "SKILL.md"
            codex_herdr.parent.mkdir(parents=True)
            codex_herdr.write_text("# herdr\n", encoding="utf-8")
            herdr_present = doctor.check_skills(home, repo=repo, env={"HOME": str(home)}, herdr_active=True)
            self.assertEqual(next(r for r in herdr_present if r.name == "skill herdr").detail, str(codex_herdr))

    def test_check_all_checks_herdr_skill_when_legacy_herdr_active(self):
        doctor = self._load_doctor()
        with tempfile.TemporaryDirectory(prefix="doctor-legacy-herdr-skill-") as tmp:
            root = Path(tmp)
            home = root / "home"
            repo = root / "repo"
            home.mkdir()
            repo.mkdir()

            def run_check_all():
                return doctor.check_all(
                    home=home,
                    repo=repo,
                    which_fn=lambda name: "/fake/bin/herdr" if name == "herdr" else None,
                    runner=lambda cmd: subprocess.CompletedProcess(cmd, 1, "", ""),
                    python=sys.executable,
                    version_info=(3, 12, 0),
                    quiet_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", ""),
                    http_get=lambda *a, **kw: None,
                    platform="linux",
                    env={"HOME": str(home)},
                )

            with mock.patch.object(readonly, "ENABLED", True):
                missing_results = run_check_all()
                herdr_warn = next((r for r in missing_results if r.name == "skill herdr"), None)
                self.assertIsNotNone(herdr_warn)
                self.assertEqual(herdr_warn.status, "warn")

                codex_herdr = home / ".codex" / "skills" / "herdr" / "SKILL.md"
                codex_herdr.parent.mkdir(parents=True)
                codex_herdr.write_text("# herdr\n", encoding="utf-8")
                present_results = run_check_all()
                herdr_ok = next((r for r in present_results if r.name == "skill herdr"), None)
                self.assertIsNotNone(herdr_ok)
                self.assertEqual((herdr_ok.status, herdr_ok.detail), ("ok", str(codex_herdr)))


class DoctorSelfInstalledSkillsTest(unittest.TestCase):
    """#235：产品自装的技能（托管标记 managed_by == "orcboard"）在三处目标根任一处时，体检认出这个版本，
    不因为没有外部技能同步目录（~/.ng-skill-sync）而报 warn 或 missing。"""

    # 编的提交号，自装标记里的 project_commit。
    COMMIT = "9b2c4e6a8d0f1325476980abcdef0123456789ab"
    SYNC_WORDS = (".ng-skill-sync", "sync_skills.py", "sync_sources.py", "bootstrap_mac.py")

    @staticmethod
    def _load_doctor():
        spec = importlib.util.spec_from_file_location(
            "doctor_self_install_under_test",
            Path(__file__).resolve().parents[1] / "tools" / "doctor.py",
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _self_install(self, root: Path) -> None:
        for skill, files in (
            ("lead", {"SKILL.md": "---\nname: lead\n---\n", "scripts/roles.py": "# roles\n", "scripts/audit.py": "# audit\n"}),
            ("catch-up", {"SKILL.md": "---\nname: catch-up\n---\n", "scripts/catchup.py": "# catchup\n"}),
        ):
            skill_dir = root / skill
            for rel, text in files.items():
                path = skill_dir / rel
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
            (skill_dir / ".ng-managed.json").write_text(
                json.dumps({
                    "managed_by": "orcboard",
                    "project_commit": self.COMMIT,
                    "content_hash": "sha256:" + ("51" if skill == "lead" else "a7") * 32,
                    "installed_at": "2026-12-02T09:30:00Z",
                }),
                encoding="utf-8",
            )

    def test_self_installed_skills_need_no_external_sync_dir(self):
        doctor = self._load_doctor()
        for rel in (".claude/skills", ".codex/skills", ".agents/skills"):
            with self.subTest(root=rel), tempfile.TemporaryDirectory(prefix="doctor-self-install-") as tmp:
                root = Path(tmp)
                home = root / "home"
                repo = root / "repo"
                home.mkdir()
                repo.mkdir()
                self._self_install(home / rel)
                # 外部技能 account-pool 由技能仓库投递、在场：缺外部技能时的正常提示不算误报，这里排除掉。
                pool = home / ".claude" / "skills" / "account-pool"
                (pool / "scripts").mkdir(parents=True)
                (pool / "SKILL.md").write_text("---\nname: account-pool\n---\n", encoding="utf-8")
                (pool / "scripts" / "pool.py").write_text("# pool\n", encoding="utf-8")
                (pool / ".ng-managed.json").write_text(
                    json.dumps({"repository_commit": "5d41402abc4b2a76b9719d911017c592ae1f0b3c",
                                "content_hash": "sha256:" + "7c" * 32}),
                    encoding="utf-8",
                )
                with mock.patch.object(readonly, "ENABLED", True):
                    results = doctor.check_all(
                        home=home,
                        repo=repo,
                        which_fn=lambda name: "/fake/bin/hc" if name == "hc" else None,
                        runner=lambda cmd: subprocess.CompletedProcess(cmd, 1, "", ""),
                        python=sys.executable,
                        version_info=(3, 12, 0),
                        quiet_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", ""),
                        http_get=lambda *a, **kw: None,
                        platform="linux",
                        env={"HOME": str(home)},
                    )
                self.assertFalse((home / ".ng-skill-sync").exists())
                false_alarms = [
                    r.line() for r in results
                    if r.status in ("warn", "missing")
                    and (r.name == "skill sync" or any(word in f"{r.name} {r.detail}" for word in self.SYNC_WORDS))
                ]
                self.assertEqual(false_alarms, [], "自装了技能，体检仍因没有外部同步目录报异常")
                lead = next(r for r in results if r.name == "skill lead")
                self.assertEqual(lead.status, "ok", lead.line())
                self.assertTrue(
                    any(r.status == "ok" and self.COMMIT[:7] in r.detail for r in results),
                    "体检没有报出自装的版本（project_commit）：\n" + "\n".join(r.line() for r in results),
                )

    def test_self_installed_without_account_pool_reports_warn_only_and_exits_zero(self):
        self.addCleanup(run.clear_fakes)
        doctor = self._load_doctor()
        with tempfile.TemporaryDirectory(prefix="doctor-no-pool-") as tmp:
            root = Path(tmp).resolve()
            home = root / "home"
            repo = root / "repo"
            home.mkdir()
            repo.mkdir()
            self._self_install(home / ".claude" / "skills")
            self.assertFalse((home / ".claude" / "skills" / "account-pool").exists())

            (repo / "orcboard").write_text("#!/usr/bin/env python3\n", encoding="utf-8")
            (repo / "skills" / "lead" / "scripts").mkdir(parents=True, exist_ok=True)
            (repo / "skills" / "lead" / "SKILL.md").write_text("# lead\n", encoding="utf-8")
            (repo / "skills" / "lead" / "scripts" / "roles.py").write_text("# roles\n", encoding="utf-8")

            link = home / ".local" / "bin" / "orcboard"
            link.parent.mkdir(parents=True)
            link.symlink_to(repo / "orcboard")

            unit = home / ".config" / "systemd" / "user" / "orcboard.service"
            unit.parent.mkdir(parents=True)
            unit.write_text("[Unit]\nDescription=OrcBoard\n", encoding="utf-8")

            token_cmd = home / ".codex" / "bin" / "modelproxy-token"
            token_cmd.parent.mkdir(parents=True)
            token_cmd.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            codex_body = (
                'model_provider = "modelproxy"\n'
                '[model_providers.modelproxy]\n'
                'name = "Model proxy"\n'
                '[model_providers.modelproxy.auth]\n'
                f'command = "{token_cmd}"\n'
            )
            (home / ".codex" / "config.toml").write_text(codex_body, encoding="utf-8")
            (home / ".codex" / "modelproxy.config.toml").write_text(codex_body, encoding="utf-8")

            hook_script = repo / "tools" / "hooks" / "ask_card_hook.py"
            hook_script.parent.mkdir(parents=True)
            hook_script.write_text("# hook\n", encoding="utf-8")
            (home / ".claude" / "settings.json").write_text(
                json.dumps({
                    "hooks": {
                        "PermissionRequest": [
                            {"hooks": [{"type": "command", "command": f'python3 "{hook_script}"'}]}
                        ]
                    }
                }),
                encoding="utf-8",
            )

            hc_state = root / "hc-state.json"
            fake_hc.init_state(hc_state)
            fake_hc.install_fake_hc(hc_state)
            terminal._reset_hc_cooldown()

            def which_fn(name):
                if name == "herdr":
                    return None
                if name == "orcboard":
                    return str(repo / "orcboard")
                if name in {"claude", "gh", "git", "codex", "hc", "loginctl"}:
                    return f"/fake/bin/{name}"
                return None

            def runner(cmd):
                joined = " ".join(str(part) for part in cmd)
                if "rev-parse --git-common-dir" in joined:
                    return subprocess.CompletedProcess(cmd, 0, str(repo / ".git") + "\n", "")
                if "core.hooksPath" in joined:
                    return subprocess.CompletedProcess(cmd, 0, ".githooks\n", "")
                if "show-user" in joined:
                    return subprocess.CompletedProcess(cmd, 0, "yes\n", "")
                if "orcboard" in joined and "status" in joined:
                    return subprocess.CompletedProcess(cmd, 0, "在运行（pid 99999）\n", "")
                if "roles.py" in joined and "check" in joined:
                    return subprocess.CompletedProcess(cmd, 0, "roles.py check ok\n", "")
                return subprocess.CompletedProcess(cmd, 1, "", "")

            env = {"HOME": str(home), "ORCBOARD_PORT": "19999"}
            skill_results = doctor.check_skills(home, repo=repo, env=env, herdr_active=False)
            self.assertFalse(
                any(r.name == "skill account-pool" for r in skill_results),
                [r.line() for r in skill_results],
            )

            buf = io.StringIO()
            real_which = shutil.which
            with mock.patch.object(readonly, "ENABLED", False), \
                 mock.patch.dict(os.environ, run.fake_env()), \
                 mock.patch("shutil.which", side_effect=lambda cmd, *a, **kw: None if cmd == "herdr" else real_which(cmd, *a, **kw)), \
                 mock.patch.object(
                     github,
                     "call",
                     return_value=github.Result(argv=("auth", "status"), returncode=0, stdout="", stderr="", kind=None),
                 ):
                code = doctor.main(
                    out=buf,
                    home=home,
                    repo=repo,
                    env=env,
                    which_fn=which_fn,
                    runner=runner,
                    python=sys.executable,
                    version_info=(3, 12, 0),
                    quiet_runner=lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, "", ""),
                    http_get=lambda *a, **kw: None,
                    platform="linux",
                )
            output = buf.getvalue()
            self.assertEqual(code, 0, output)
            self.assertNotIn("missing: skill account-pool", output)
            self.assertNotIn("missing:", output)
            self.assertIn("warn: account pool", output)


if __name__ == "__main__":
    unittest.main()
