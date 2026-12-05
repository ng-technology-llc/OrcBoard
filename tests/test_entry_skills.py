"""`orcboard skills install|sync|status` 自装产品技能、保护未托管目录、自动清理安全闸认自装标记、
`install.sh` 第 3 步改用自装（#235，先写的红测试）。

约定（单子验收里写明的）：
- 自有技能只有检出里的 `skills/lead`、`skills/catch-up`；默认目标根是 `$HOME` 下的
  `.claude/skills`、`.codex/skills`、`.agents/skills`；`--dir <目录>` 把目标根换成这一个目录。
- 装好的每个技能目录里写 `.ng-managed.json`：`managed_by == "orcboard"`、`project_commit`（检出的提交）、
  `content_hash`、`installed_at`。
- 目标位置已有目录、但没有 `managed_by == "orcboard"` 的合法托管标记：拒绝覆盖、原目录逐字节不变、
  打印迁移接管指引（含这个目录和 `orcboard skills install`，说明先备份或移出），退出码 3。
- `--json` 的输出按 `docs/contract/schemas/commands/skills-*.schema.json` 严格校验；
  失败时按 `docs/contract/commands.md` 的通用形状 `{"ok": false, "error": {"code", "message"}}`。

命令一律经 `tests.support.run.orcboard` 起真的检出入口，`HOME` 是每条用例自己的临时目录；
不读本机真的 `~/.claude/skills`，不调真的 `hc`。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import resources
from tests.support import run
from tools.contract_check import Validator

CHECKOUT = run.CHECKOUT
SCHEMAS_DIR = CHECKOUT / "docs" / "contract" / "schemas" / "commands"
MANIFEST = CHECKOUT / "docs" / "contract" / "schemas" / "manifest.json"
OWN_SKILLS = ("lead", "catch-up")
ROOT_RELS = (".claude/skills", ".codex/skills", ".agents/skills")
MARKER = ".ng-managed.json"
INSTALL_SCHEMA = "skills-install.schema.json"
STATUS_SCHEMA = "skills-status.schema.json"

# 外部技能仓库投递的目录用的托管标记（编的）：没有 managed_by == "orcboard"。
EXTERNAL_MARKER = {
    "source": "skills-repo",
    "repository_commit": "5d41402abc4b2a76b9719d911017c592ae1f0b3c",
    "content_hash": "sha256:" + "7c" * 32,
    "delivered_at": "2026-11-30T07:15:00Z",
}
# 一个格式对、但哪个仓库里都没有的提交号（编的）。
ABSENT_COMMIT = "0f1e2d3c4b5a69788796a5b4c3d2e1f00f1e2d3c"


def _git_out(cwd: Path, *args: str) -> str:
    done = run.run(["git", *args], cwd=cwd)
    if done.code != 0:
        raise AssertionError(f"git {' '.join(args)} 失败（退出 {done.code}）：{done.err}")
    return done.out.strip()


def _checkout_head() -> str:
    return _git_out(CHECKOUT, "rev-parse", "HEAD")


def _tracked(skill: str) -> list[str]:
    """检出里 `skills/<skill>` 下受 git 跟踪的文件，相对技能目录的路径。"""
    out = _git_out(CHECKOUT, "ls-files", "-z", "--", f"skills/{skill}")
    prefix = f"skills/{skill}/"
    return sorted(name[len(prefix):] for name in out.split("\0") if name.startswith(prefix))


def _snapshot(root: Path) -> dict[str, tuple]:
    """root 下每一项：目录、链接目标，或文件的字节和权限位。"""
    out: dict[str, tuple] = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root).as_posix()
        if path.is_symlink():
            out[rel] = ("link", os.readlink(path))
        elif path.is_dir():
            out[rel] = ("dir",)
        else:
            out[rel] = ("file", path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
    return out


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _strings(value) -> list[str]:
    """JSON 值里出现的全部字符串（键和值）。"""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        found: list[str] = []
        for key, item in value.items():
            found.append(str(key))
            found.extend(_strings(item))
        return found
    if isinstance(value, list):
        found = []
        for item in value:
            found.extend(_strings(item))
        return found
    return []


def _names_dir(value, root_rel: str, skill: str) -> bool:
    """JSON 里有没有指到 `<root_rel>/<skill>` 的地方：一个字符串里写全了，或同一个对象里分开写了根和技能名。"""
    whole = f"{root_rel}/{skill}"
    if any(whole in text for text in _strings(value)):
        return True
    if isinstance(value, dict):
        texts = [item for item in value.values() if isinstance(item, str)]
        if any(root_rel in text for text in texts) and skill in texts:
            return True
        return any(_names_dir(item, root_rel, skill) for item in value.values())
    if isinstance(value, list):
        return any(_names_dir(item, root_rel, skill) for item in value)
    return False


def _validator(name: str) -> Validator:
    schema = json.loads((SCHEMAS_DIR / name).read_text(encoding="utf-8"))
    return Validator(schema, strict=True)


def _foreign_skill(dest: Path, skill: str, marker_kind: str) -> Path:
    """在 dest 放一个不归 OrcBoard 管的同名技能目录（两份以上的文件，内容是编的），返回它。"""
    _write(dest / "SKILL.md", f"---\nname: {skill}\ndescription: 编的外部版本\n---\n\n外部同步投递的 {skill}。\n")
    _write(dest / "scripts" / "helper.py", "print('外部版本的脚本')\n")
    _write(dest / "scripts" / "notes.txt", "第一行\n第二行\n")
    marker = dest / MARKER
    if marker_kind == "external":
        _write(marker, json.dumps(EXTERNAL_MARKER, ensure_ascii=False, indent=2) + "\n")
    elif marker_kind == "other_owner":
        _write(marker, json.dumps({
            "managed_by": "ng-skill-sync",
            "project_commit": _checkout_head(),
            "content_hash": "sha256:" + "3a" * 32,
            "installed_at": "2026-11-29T22:40:00Z",
        }) + "\n")
    elif marker_kind == "broken":
        _write(marker, '{"managed_by": "orcboard", "project_commit": \n')
    elif marker_kind == "not_object":
        _write(marker, '["orcboard", "managed"]\n')
    elif marker_kind != "none":
        raise ValueError(marker_kind)
    return dest


class _HomeCase(unittest.TestCase):
    def setUp(self) -> None:
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="entry-skills-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.head = _checkout_head()

    def orc(self, *args, home: Path | None = None) -> run.Done:
        env = {"HOME": str(home or self.home)}
        return run.orcboard("skills", *[os.fspath(a) for a in args], cwd=self.tmp, env=env)

    def read_marker(self, skill_dir: Path) -> dict:
        path = skill_dir / MARKER
        self.assertTrue(path.is_file(), f"没有托管标记：{path}")
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertIsInstance(data, dict, f"{path} 不是 JSON 对象")
        return data

    def assert_managed_marker(self, skill_dir: Path) -> dict:
        data = self.read_marker(skill_dir)
        self.assertEqual(data.get("managed_by"), "orcboard", data)
        self.assertEqual(data.get("project_commit"), self.head, data)
        content_hash = data.get("content_hash")
        self.assertIsInstance(content_hash, str, data)
        self.assertTrue(content_hash.strip(), data)
        installed_at = data.get("installed_at")
        self.assertIsInstance(installed_at, str, data)
        try:
            datetime.fromisoformat(installed_at.replace("Z", "+00:00"))
        except ValueError:
            self.fail(f"installed_at 不是 ISO 8601 时间：{installed_at!r}")
        return data

    def assert_same_as_checkout(self, skill_dir: Path, skill: str) -> None:
        """检出里受跟踪的每个文件都装上了、字节一样；检出里可执行的，装好的也可执行。"""
        for rel in _tracked(skill):
            source = CHECKOUT / "skills" / skill / rel
            if not source.is_file():
                continue
            installed = skill_dir / rel
            self.assertTrue(installed.is_file(), f"没装上：{installed}")
            self.assertEqual(installed.read_bytes(), source.read_bytes(), f"内容不同：{installed}")
            if os.access(source, os.X_OK):
                self.assertTrue(os.access(installed, os.X_OK), f"丢了可执行位：{installed}")

    def assert_blocked(self, done: run.Done, conflict: Path, rel: str) -> None:
        """退出码 3；标准错误第一行是「小写词: 原因」；指引里有冲突目录、先备份或移出、再跑 orcboard skills install。"""
        self.assertEqual(done.code, 3, f"stdout:\n{done.out}\nstderr:\n{done.err}")
        lines = done.err.splitlines()
        self.assertTrue(lines, "标准错误是空的")
        self.assertRegex(lines[0], r"^[a-z][a-z_-]*: \S")
        text = done.out + done.err
        self.assertTrue(str(conflict) in text or f"~/{rel}" in text, f"指引里没有冲突目录 {conflict}：\n{text}")
        self.assertIn("orcboard skills install", text)
        self.assertTrue("备份" in text or "移出" in text, f"指引里没说先备份或移出：\n{text}")


class SkillsInstallDirTest(_HomeCase):
    """`--dir` 装到隔离目录：只装自有技能、写托管标记、--json 合 schema、重装不留中间目录。"""

    def test_install_dir_writes_own_skills_with_marker_and_schema_valid_json(self) -> None:
        dest = self.tmp / "target-root"
        dest.mkdir()
        done = self.orc("install", "--dir", dest, "--json")
        self.assertEqual(done.code, 0, f"stdout:\n{done.out}\nstderr:\n{done.err}")
        payload = json.loads(done.out)
        self.assertEqual(_validator(INSTALL_SCHEMA).validate(payload), [], payload)
        self.assertIs(payload.get("ok"), True, payload)

        self.assertEqual(sorted(p.name for p in dest.iterdir()), sorted(OWN_SKILLS))
        hashes = {}
        for skill in OWN_SKILLS:
            marker = self.assert_managed_marker(dest / skill)
            hashes[skill] = marker["content_hash"]
            self.assert_same_as_checkout(dest / skill, skill)
        self.assertNotEqual(hashes["lead"], hashes["catch-up"])
        # --dir 只写这个目录，不碰 HOME 下的三处目标根。
        for rel in ROOT_RELS:
            self.assertFalse((self.home / rel).exists(), f"--dir 时不该写 {rel}")

        again = self.orc("install", "--dir", dest)
        self.assertEqual(again.code, 0, f"stdout:\n{again.out}\nstderr:\n{again.err}")
        self.assertEqual(sorted(p.name for p in dest.iterdir()), sorted(OWN_SKILLS))
        for skill in OWN_SKILLS:
            marker = self.assert_managed_marker(dest / skill)
            self.assertEqual(marker["content_hash"], hashes[skill], f"{skill} 内容没变，content_hash 却变了")

    def test_sync_refreshes_a_stale_managed_install_to_checkout_content(self) -> None:
        dest = self.tmp / "target-root"
        dest.mkdir()
        first = self.orc("install", "--dir", dest)
        self.assertEqual(first.code, 0, f"stdout:\n{first.out}\nstderr:\n{first.err}")
        fresh_hash = self.read_marker(dest / "lead")["content_hash"]

        root_commit = _git_out(CHECKOUT, "rev-list", "--max-parents=0", "HEAD").split()[-1]
        lead = dest / "lead"
        _write(lead / "SKILL.md", "---\nname: lead\n---\n\n旧版本的说明。\n")
        _write(lead / "scripts" / "stale_tool.py", "print('上一版留下的脚本')\n")
        old_marker = dict(self.read_marker(lead))
        old_marker.update({"project_commit": root_commit, "content_hash": "sha256:" + "0" * 64})
        _write(lead / MARKER, json.dumps(old_marker) + "\n")

        done = self.orc("sync", "--dir", dest)
        self.assertEqual(done.code, 0, f"stdout:\n{done.out}\nstderr:\n{done.err}")
        self.assertEqual(sorted(p.name for p in dest.iterdir()), sorted(OWN_SKILLS))
        self.assertFalse((lead / "scripts" / "stale_tool.py").exists(), "同步后还留着源里没有的旧文件")
        self.assert_same_as_checkout(lead, "lead")
        marker = self.assert_managed_marker(lead)
        self.assertEqual(marker["content_hash"], fresh_hash)
        self.assert_managed_marker(dest / "catch-up")

    def test_blocked_sync_changes_no_target_and_leaves_no_staging(self) -> None:
        dest = self.tmp / "target-root"
        dest.mkdir()
        first = self.orc("install", "--dir", dest)
        self.assertEqual(first.code, 0, f"stdout:\n{first.out}\nstderr:\n{first.err}")

        # lead 是旧的托管版本，等着更新；catch-up 被换成外部同步的目录。
        root_commit = _git_out(CHECKOUT, "rev-list", "--max-parents=0", "HEAD").split()[-1]
        lead = dest / "lead"
        _write(lead / "SKILL.md", "---\nname: lead\n---\n\n旧版本的说明。\n")
        old_marker = dict(self.read_marker(lead))
        old_marker.update({"project_commit": root_commit, "content_hash": "sha256:" + "0" * 64})
        _write(lead / MARKER, json.dumps(old_marker) + "\n")
        shutil.rmtree(dest / "catch-up")
        conflict = _foreign_skill(dest / "catch-up", "catch-up", "external")
        before = _snapshot(dest)

        done = self.orc("sync", "--dir", dest)
        self.assert_blocked(done, conflict, "catch-up")
        self.assertEqual(_snapshot(dest), before, "被拦下的一轮改了目标目录（应当一处都不动、不留中间目录）")


class SkillsInstallDefaultRootsTest(_HomeCase):
    """不带 --dir：装进 HOME 下三处目标根，外部技能目录原样不动。"""

    def test_install_fills_three_roots_and_leaves_external_skills_untouched(self) -> None:
        for rel in ROOT_RELS:
            (self.home / rel).mkdir(parents=True)
        external = {
            ".claude/skills": "account-pool",
            ".codex/skills": "vault-project-secrets",
            ".agents/skills": "account-pool",
        }
        for rel, name in external.items():
            ext = self.home / rel / name
            _write(ext / "SKILL.md", f"---\nname: {name}\n---\n\n外部技能 {name}。\n")
            _write(ext / "scripts" / "main.py", "print('外部技能脚本')\n")
            _write(ext / MARKER, json.dumps(EXTERNAL_MARKER) + "\n")
        before = {rel: _snapshot(self.home / rel / name) for rel, name in external.items()}

        done = self.orc("install")
        self.assertEqual(done.code, 0, f"stdout:\n{done.out}\nstderr:\n{done.err}")
        for rel in ROOT_RELS:
            root = self.home / rel
            self.assertEqual(
                sorted(p.name for p in root.iterdir()),
                sorted({*OWN_SKILLS, external[rel]}),
                f"{rel} 下多了或少了目录",
            )
            for skill in OWN_SKILLS:
                self.assert_managed_marker(root / skill)
                for sample in ("SKILL.md", "scripts/audit.py") if skill == "lead" else ("SKILL.md", "scripts/catchup.py"):
                    self.assertEqual(
                        (root / skill / sample).read_bytes(),
                        (CHECKOUT / "skills" / skill / sample).read_bytes(),
                        f"{rel}/{skill}/{sample}",
                    )
            self.assertEqual(_snapshot(root / external[rel]), before[rel], f"{rel}/{external[rel]} 被改了")


class SkillsUnmanagedGuardTest(_HomeCase):
    """三处目标根里已有、但不归 OrcBoard 管的同名目录：install、sync 都退出 3，原目录逐字节不变。"""

    CASES = (
        (".claude/skills", "lead", "none"),
        (".codex/skills", "lead", "external"),
        (".agents/skills", "catch-up", "broken"),
        (".claude/skills", "catch-up", "other_owner"),
        (".codex/skills", "catch-up", "not_object"),
        (".agents/skills", "lead", "external"),
    )

    def test_unmanaged_same_name_dir_blocks_install_and_sync(self) -> None:
        for index, (rel, skill, kind) in enumerate(self.CASES):
            for word, extra in (("install", ()), ("sync", ()), ("install", ("--json",))):
                with self.subTest(root=rel, skill=skill, marker=kind, word=word, extra=extra):
                    home = self.tmp / f"home-{index}-{word}-{len(extra)}"
                    home.mkdir()
                    for root_rel in ROOT_RELS:
                        (home / root_rel).mkdir(parents=True)
                    conflict = _foreign_skill(home / rel / skill, skill, kind)
                    before = _snapshot(conflict)

                    done = self.orc(word, *extra, home=home)
                    self.assert_blocked(done, conflict, f"{rel}/{skill}")
                    self.assertEqual(_snapshot(conflict), before, f"{conflict} 被改了")
                    if extra:
                        payload = json.loads(done.out)
                        self.assertIs(payload.get("ok"), False, payload)
                        error = payload.get("error")
                        self.assertIsInstance(error, dict, payload)
                        self.assertEqual(error.get("code"), done.err.splitlines()[0].split(":", 1)[0], payload)
                        self.assertIsInstance(error.get("message"), str, payload)
                        self.assertTrue(error["message"].strip(), payload)


class SkillsStatusTest(_HomeCase):
    """`skills status --json` 合 schema，报出装好的版本和不归 OrcBoard 管的目录。"""

    def test_status_json_reports_installed_version_and_unmanaged_dir(self) -> None:
        for rel in ROOT_RELS:
            (self.home / rel).mkdir(parents=True)
        installed = self.orc("install")
        self.assertEqual(installed.code, 0, f"stdout:\n{installed.out}\nstderr:\n{installed.err}")

        done = self.orc("status", "--json")
        self.assertEqual(done.code, 0, f"stdout:\n{done.out}\nstderr:\n{done.err}")
        payload = json.loads(done.out)
        self.assertEqual(_validator(STATUS_SCHEMA).validate(payload), [], payload)
        self.assertIs(payload.get("ok"), True, payload)
        self.assertIn(self.head, _strings(payload), "status 没报出装好的版本（project_commit）")

        other_home = self.tmp / "other-home"
        for rel in ROOT_RELS:
            (other_home / rel).mkdir(parents=True)
        conflict = _foreign_skill(other_home / ".codex/skills" / "lead", "lead", "external")
        before = _snapshot(conflict)
        seen = self.orc("status", "--json", home=other_home)
        self.assertIn(seen.code, (0, 1), f"stdout:\n{seen.out}\nstderr:\n{seen.err}")
        seen_payload = json.loads(seen.out)
        self.assertEqual(_validator(STATUS_SCHEMA).validate(seen_payload), [], seen_payload)
        self.assertTrue(
            _names_dir(seen_payload, ".codex/skills", "lead"),
            f"status 没报出不归 OrcBoard 管的目录 {conflict}：{seen_payload}",
        )
        self.assertEqual(_snapshot(conflict), before)


class SkillsSchemaTest(unittest.TestCase):
    """两份命令 schema：照 term-*.schema.json 的样子、带示例、严格校验，不进 manifest.json。"""

    def test_schemas_have_examples_that_validate_strictly_and_stay_out_of_manifest(self) -> None:
        manifest_text = MANIFEST.read_text(encoding="utf-8")
        for name in (INSTALL_SCHEMA, STATUS_SCHEMA):
            with self.subTest(schema=name):
                path = SCHEMAS_DIR / name
                self.assertTrue(path.is_file(), f"没有 {path.relative_to(CHECKOUT)}")
                schema = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(schema.get("$id"), f"orcboard/contract/commands/{name}")
                examples = schema.get("examples")
                self.assertIsInstance(examples, list, f"{name} 没有 examples")
                self.assertTrue(examples, f"{name} 的 examples 是空的")
                validator = Validator(schema, strict=True)
                for index, example in enumerate(examples):
                    self.assertEqual(validator.validate(example), [], f"{name} 第 {index} 个示例不合 schema")
                self.assertIsInstance(examples[0], dict, f"{name} 第 0 个示例不是对象")
                tampered = {**examples[0], "unexpected_field": 1}
                self.assertNotEqual(validator.validate(tampered), [], f"{name} 收下了多余字段")
                self.assertNotIn(name, manifest_text, f"{name} 不该进 manifest.json")


def _init_single_root_repo(repo: Path) -> str:
    repo.mkdir(parents=True)
    for args in (("init", "-q"), ("config", "user.email", "dev@example.com"), ("config", "user.name", "Demo Developer")):
        subprocess.run(["git", "-C", str(repo), *args], check=True)
    _write(repo / "README.md", "# demo\n")
    _write(repo / "skills" / "lead" / "scripts" / "audit.py", "#!/usr/bin/env python3\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    return subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()


class SelfInstallLeadGateTest(unittest.TestCase):
    """自动清理的安全闸：三处目标根里自装的托管标记，project_commit 必须是本仓库里真有的提交。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="entry-skills-gate-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "repo"
        self.head = _init_single_root_repo(self.repo)
        self.home = self.tmp / "home"

    def gate(self, rel: str, marker: str | None) -> str:
        skill = self.home / rel / "lead"
        audit = _write(skill / "scripts" / "audit.py", "# 自装的 audit\n")
        path = skill / MARKER
        if path.exists():
            path.unlink()
        if marker is not None:
            _write(path, marker)
        return resources.Resources(audit=audit, audit_cwd=self.repo)._lead_gate_reason()

    def test_self_install_marker_must_name_a_commit_of_this_repository(self) -> None:
        def own(**fields) -> str:
            data = {
                "managed_by": "orcboard",
                "project_commit": self.head,
                "content_hash": "sha256:" + "4e" * 32,
                "installed_at": "2026-12-01T08:00:00Z",
            }
            data.update(fields)
            return json.dumps({k: v for k, v in data.items() if v is not None})

        cases = (
            ("合法的自装标记", own(), ""),
            ("project_commit 不是本仓库的提交", own(project_commit=ABSENT_COMMIT), resources.AUTO_PAUSE_RECORD),
            ("缺 project_commit", own(project_commit=None), resources.AUTO_PAUSE_RECORD),
            ("标记不是 JSON", '{"managed_by": "orcboard", ', resources.AUTO_PAUSE_RECORD),
            ("没有标记", None, resources.AUTO_PAUSE_RECORD),
        )
        for rel in ROOT_RELS:
            for label, marker, expected in cases:
                with self.subTest(root=rel, case=label):
                    self.assertEqual(self.gate(rel, marker), expected)

    def test_external_marker_with_other_managed_by_still_passes(self) -> None:
        """外部同步写的完好标记带别的 managed_by：不算受损，照原逻辑放行，不暂停自动清理。"""
        marker = json.dumps({
            "managed_by": "skills-sync",
            "project_commit": self.head,
            "content_hash": "sha256:" + "5b" * 32,
            "installed_at": "2026-12-01T09:30:00Z",
        })
        for rel in ROOT_RELS:
            with self.subTest(root=rel):
                self.assertEqual(self.gate(rel, marker), "")


class InstallShSkillsStepTest(unittest.TestCase):
    """`install.sh` 第 3 步：改用 `orcboard skills install`，外部技能缺了不再硬停，不停外部同步定时器；
    真装时遇到外部同步的同名目录，打印迁移指引后接着往下装。"""

    STUB_ORCBOARD = """#!/usr/bin/env python3
import json, os, sys
with open(os.environ["ORCBOARD_TEST_CALLS"], "a", encoding="utf-8") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\\n")
if sys.argv[1:2] == ["skills"]:
    os.execv(sys.executable, [sys.executable, {real!r}, *sys.argv[1:]])
sys.exit(0)
"""
    STUB_LOGGED = '#!/bin/sh\nprintf "%s %s\\n" "$(basename "$0")" "$*" >> "$ORCBOARD_TEST_CALLS"\n{tail}'

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="entry-skills-install-sh-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        shutil.copy2(CHECKOUT / "install.sh", self.repo / "install.sh")
        orcboard = _write(self.repo / "orcboard", self.STUB_ORCBOARD.format(real=str(CHECKOUT / "orcboard")))
        orcboard.chmod(0o755)
        _write(self.repo / "tools" / "doctor.py", "# doctor\n")
        _write(self.repo / "skills" / "lead" / "SKILL.md", "---\nname: lead\n---\n")
        _write(self.repo / "skills" / "lead" / "scripts" / "roles.py", "#!/usr/bin/env python3\n")
        _write(self.repo / "skills" / "catch-up" / "SKILL.md", "---\nname: catch-up\n---\n")
        self.calls = self.tmp / "calls.log"
        self.calls.write_text("", encoding="utf-8")
        self.stub_bin = self.tmp / "stub-bin"
        self.stub_bin.mkdir()
        stubs = {
            "gh": 'if [ "$1" = api ]; then echo true; fi\nexit 0\n',
            "hc": "echo hc 0.1.0\n",
            "node": "echo v20.10.0\n",
            "claude": 'if [ "$1" = "auth" ]; then echo \'{"loggedIn":true}\'; fi\n',
            "codex": "echo codex 0.1\n",
            "systemctl": "exit 0\n",
            "launchctl": "exit 0\n",
            "loginctl": "echo yes\n",
        }
        for name, tail in stubs.items():
            script = _write(self.stub_bin / name, self.STUB_LOGGED.format(tail=tail))
            script.chmod(0o755)

    def dry_run(self, extra_env: dict[str, str]) -> subprocess.CompletedProcess:
        return self.install_sh("--dry-run", extra_env=extra_env)

    def install_sh(self, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        py_dir = str(Path(sys.executable).resolve().parent)
        env = {
            "HOME": str(self.home),
            "PATH": os.pathsep.join([str(self.stub_bin), py_dir, "/usr/bin", "/bin"]),
            "LANG": "C.UTF-8",
            "ORCBOARD_PLATFORM": "linux",
            "ORCBOARD_TEST_CALLS": str(self.calls),
            **(extra_env or {}),
        }
        return subprocess.run(
            ["bash", str(self.repo / "install.sh"), *args, "--without-usage"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=60,
        )

    @staticmethod
    def step3(stdout: str) -> str:
        match = re.search(r"^== 3\..*?(?=^== 4\.)", stdout, re.S | re.M)
        return match.group(0) if match else ""

    def test_step3_uses_skills_install_without_hard_stop_on_external_skills(self) -> None:
        for label, extra_env in (
            ("没有设技能仓库", {}),
            ("设了技能仓库", {"ORCBOARD_SKILLS_REPO": "example-org/skills"}),
        ):
            with self.subTest(case=label):
                self.calls.write_text("", encoding="utf-8")
                proc = self.dry_run(extra_env)
                self.assertEqual(proc.returncode, 0, f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")
                section = self.step3(proc.stdout)
                self.assertTrue(section, f"没找到第 3 步到第 4 步之间的输出：\n{proc.stdout}")
                self.assertIn("orcboard skills install", section)
                self.assertNotIn("真装时会停在这里", section, "外部技能缺了仍是装产品的硬阻断")

                calls = self.calls.read_text(encoding="utf-8").splitlines()
                orcboard_calls = [json.loads(line) for line in calls if line.startswith("[")]
                self.assertFalse(
                    [c for c in orcboard_calls if c[:2] in (["skills", "install"], ["skills", "sync"])],
                    f"dry-run 真的跑了安装：{orcboard_calls}",
                )
                for rel in ROOT_RELS:
                    for skill in OWN_SKILLS:
                        self.assertFalse((self.home / rel / skill).exists(), f"dry-run 写了 {rel}/{skill}")
                stopped = [
                    line for line in calls
                    if line.startswith(("systemctl ", "launchctl "))
                    and re.search(r"\b(disable|stop|bootout|unload|mask)\b", line)
                ]
                self.assertEqual(stopped, [], "安装脚本停了定时器或服务")
                said = [
                    line for line in proc.stdout.splitlines()
                    if "sync" in line and re.search(r"\b(disable|stop|bootout|unload|mask)\b", line)
                ]
                self.assertEqual(said, [], "安装脚本要停外部同步定时器")

    def test_real_run_passes_step3_when_roots_hold_externally_synced_skills(self) -> None:
        """非 dry-run：三处根里都是外部同步投递的 lead、catch-up 时，真跑 `orcboard skills install`（被拦下、退出 3），
        安装脚本打印迁移指引后走到第 4 步，原目录逐字节不变。脚本截在第 4 步的标题行之后，不跑后面的真实步骤。"""
        text = (CHECKOUT / "install.sh").read_text(encoding="utf-8")
        head, sep, rest = text.partition('\nstep "4. ')
        self.assertTrue(sep, "install.sh 里没找到第 4 步的标题行")
        _write(self.repo / "install.sh", head + sep + rest[: rest.index("\n") + 1] + "exit 0\n")

        before: dict[str, dict[str, tuple]] = {}
        for rel in ROOT_RELS:
            _foreign_skill(self.home / rel / "lead", "lead", "external")
            _foreign_skill(self.home / rel / "catch-up", "catch-up", "other_owner")
            before[rel] = _snapshot(self.home / rel)

        proc = self.install_sh()
        shown = f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        self.assertEqual(proc.returncode, 0, shown)
        self.assertTrue(self.step3(proc.stdout), f"没走过第 3 步、到第 4 步：\n{shown}")

        calls = self.calls.read_text(encoding="utf-8").splitlines()
        orcboard_calls = [json.loads(line) for line in calls if line.startswith("[")]
        self.assertIn(["skills", "install"], orcboard_calls, f"第 3 步没真跑 orcboard skills install：{orcboard_calls}")
        output = proc.stdout + proc.stderr
        self.assertTrue("备份" in output or "移出" in output, f"没打印迁移指引：\n{shown}")
        for rel in ROOT_RELS:
            self.assertEqual(_snapshot(self.home / rel), before[rel], f"{rel} 被改了")


if __name__ == "__main__":
    unittest.main()
