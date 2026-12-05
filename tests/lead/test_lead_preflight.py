"""Preflight 分支逻辑测试（#272）：`HC_TERMINAL_ID` 与 `HERDR_ENV=1` 两条底座检查。"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = ROOT / "skills" / "lead"
SKILL_MD = SKILL_DIR / "SKILL.md"
TIMEOUT = 60


def extract_preflight_bash(skill_text: str) -> str:
    """从 `## Preflight` 小节提取第一个 bash 代码块正文。"""
    match = re.search(
        r"^## Preflight\b.*?```bash\n(.*?)\n```",
        skill_text,
        flags=re.MULTILINE | re.DOTALL,
    )
    if not match:
        raise AssertionError("skills/lead/SKILL.md 中缺少 ## Preflight 的 bash 代码块")
    return match.group(1)


def make_stub(directory: Path, name: str, body: str) -> Path:
    path = directory / name
    path.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def real_tool(name: str) -> str | None:
    """跳过技能外壳目录（如 gh_guard）找到本机真实命令路径。"""
    if name == "python3":
        return sys.executable
    kept = [
        directory
        for directory in os.environ.get("PATH", "").split(os.pathsep)
        if directory and not os.path.exists(os.path.join(directory, os.pardir, "gh_guard.py"))
    ]
    return shutil.which(name, path=os.pathsep.join(kept))


class PreflightBranchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-preflight-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir()
        self.log_file = self.tmp / "calls.log"

        # 只链接测试需要的基础命令，确保 PATH 中默认不存在宿主机的 herdr/hc/gh。
        for tool in ("bash", "sh", "git", "python3", "cat", "dirname", "pwd", "env", "uname", "tr"):
            found = real_tool(tool)
            if found:
                target = self.bin_dir / tool
                if not target.exists():
                    target.symlink_to(found)

        git_bin = str(self.bin_dir / "git")
        base_env = {
            "PATH": str(self.bin_dir),
            "HOME": str(self.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        subprocess.run([git_bin, "init", "-q", "-b", "main"], cwd=self.repo, env=base_env, check=True)
        make_stub(self.bin_dir, "gh", 'printf "gh %s\\n" "$*" >> "$PREFLIGHT_LOG"\nexit 0')

    def run_preflight(self, extra_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        skill_text = SKILL_MD.read_text(encoding="utf-8")
        snippet = extract_preflight_bash(skill_text).replace("<skill-dir>", str(SKILL_DIR))
        env = {
            "PATH": str(self.bin_dir),
            "HOME": str(self.home),
            "ORCBOARD_HOME": str(ROOT),
            "PREFLIGHT_LOG": str(self.log_file),
            "LEAD_ROLES_LOCAL": str(self.tmp / "no-roles-local.json"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            **extra_env,
        }
        return subprocess.run(
            ["bash", "-c", snippet],
            cwd=self.repo,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=TIMEOUT,
        )

    def test_hc_terminal_id_branch_passes_without_herdr(self):
        make_stub(
            self.bin_dir,
            "hc",
            'printf "hc %s\\n" "$*" >> "$PREFLIGHT_LOG"\n'
            'if [ "$1" = "server" ] && [ "$2" = "status" ]; then exit 0; fi\n'
            'if [ "$1" = "read" ]; then printf "Opus 5.5 · effort: high\\n"; exit 0; fi\n'
            "exit 1",
        )
        res = self.run_preflight({"HC_TERMINAL_ID": "t1b"})
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNotIn("missing:", res.stdout + res.stderr)
        self.assertIn("ok: Opus 5.5 high", res.stdout)
        calls = self.log_file.read_text(encoding="utf-8").splitlines()
        self.assertIn("hc server status", calls)
        self.assertIn("hc read t1b --lines 400", calls)

    def test_hc_server_down_prints_missing_hint(self):
        make_stub(
            self.bin_dir,
            "hc",
            'printf "hc %s\\n" "$*" >> "$PREFLIGHT_LOG"\n'
            'if [ "$1" = "server" ] && [ "$2" = "status" ]; then exit 1; fi\n'
            'if [ "$1" = "read" ]; then exit 1; fi\n'
            "exit 1",
        )
        res = self.run_preflight({"HC_TERMINAL_ID": "t1b"})
        self.assertIn("missing:", res.stdout)
        self.assertIn("hc server", res.stdout)

    def test_hc_wrong_session_model_prints_missing_from_check_session(self):
        make_stub(
            self.bin_dir,
            "hc",
            'printf "hc %s\\n" "$*" >> "$PREFLIGHT_LOG"\n'
            'if [ "$1" = "server" ] && [ "$2" = "status" ]; then exit 0; fi\n'
            'if [ "$1" = "read" ]; then printf "Haiku 5.5 · effort: high\\n"; exit 0; fi\n'
            "exit 1",
        )
        res = self.run_preflight({"HC_TERMINAL_ID": "t1b"})
        self.assertIn("missing:", res.stdout)
        self.assertIn("Opus 5.5", res.stdout)

    def test_herdr_env_branch_keeps_working(self):
        herdr_skill = self.tmp / "herdr-skill.md"
        herdr_skill.write_text("# herdr\n", encoding="utf-8")
        make_stub(
            self.bin_dir,
            "herdr",
            'printf "herdr %s\\n" "$*" >> "$PREFLIGHT_LOG"\n'
            'if [ "$1" = "--version" ]; then printf "herdr 0.9.5\\n"; exit 0; fi\n'
            'if [ "$1" = "status" ]; then exit 0; fi\n'
            'if [ "$1" = "pane" ] && [ "$2" = "read" ]; then printf "Opus 5.5 · effort: high\\n"; exit 0; fi\n'
            "exit 1",
        )
        res = self.run_preflight({
            "HERDR_ENV": "1",
            "HERDR_PANE_ID": "w1:p1",
            "ORCBOARD_HERDR_SKILL": str(herdr_skill),
        })
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertNotIn("missing:", res.stdout + res.stderr)
        self.assertIn("ok: Opus 5.5 high", res.stdout)
        calls = self.log_file.read_text(encoding="utf-8").splitlines()
        self.assertIn("herdr --version", calls)
        self.assertIn("herdr status", calls)
        self.assertIn("herdr pane read w1:p1 --source visible", calls)

    def test_skill_md_documents_hc_branch_and_workspace_context(self):
        text = SKILL_MD.read_text(encoding="utf-8")
        self.assertIn("hc server status", text)
        self.assertIn('hc read "$HC_TERMINAL_ID" --lines 400', text)
        self.assertIn("HC_TERMINAL_ID", text)
        self.assertIn("ORC_PROJECT", text)


if __name__ == "__main__":
    unittest.main()
