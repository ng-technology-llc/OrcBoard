"""忽略清单（#24）：根目录的 .gitignore 管住本机常见的私人文件和工具产物。只写验收和不变式。

怎么核：每个测试在临时目录里建一个空仓库（下面叫「世界」），把检出里的两份忽略文件（根目录的 .gitignore 和
ui/.gitignore）原样放进去，再用 `git check-ignore --no-index` 问每个路径归哪条规则管。路径不用真的存在，结论不取决于
当前检出里碰巧有什么文件。只有「全部加进去」那两例真的把文件建出来（也在临时仓库里），跑 `git add -A`、`git add .`
看暂存区里进了什么。测试只在临时目录里建仓库和文件；对当前检出只读一次 `git ls-files`。

本文件里每一次 git 调用都带 `-c core.excludesFile=<临时目录里的一个空文件>`，挡掉本机的全局忽略设置：开发机上有
全局忽略时，删掉一条规则测试也可能不红。建仓库用空的模板目录，本机模板里带的 .git/info/exclude 也进不来。

几张表照 #24 的单子抄：
- ADDED_GROUPS：要加的 43 条规则，连分组和注释；每条规则配一个只归它一条管的路径。
- LOCAL_PATHS：验收第一条的 43 个路径，逐个都要被忽略。
- EXISTING_PATHS：原有 15 条规则各管的一个路径，照旧归原来那条规则管。
- REPO_PATHS：23 个不该被忽略的路径，多数是照着某条新规则挑的反例（ui/src/db.ts 对 *.db，docs/logs.md 对 logs/）。
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ROOT_IGNORE = ROOT / ".gitignore"
UI_IGNORE = ROOT / "ui" / ".gitignore"

# 上限放宽：结论不取决于机器快慢。
TIMEOUT = 300

# 钩子里 git 会设的变量；测试在钩子里跑时不能带给自己建的仓库（tools/check-fast.sh 第 11 行同一组）。
GIT_HOOK_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")
# 会把 git 引到别处去读全局设置的变量；造全局忽略文件的那几例从不带它们的环境起步，再只设自己要用的那一个。
GLOBAL_CONFIG_VARS = ("GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "XDG_CONFIG_HOME")

# 根目录 .gitignore 原有的 11 条和 ui/.gitignore 原有的 4 条（不变式：一条不删、不改）。
EXISTING_ROOT_RULES = [
    "__pycache__/",
    "*.pyc",
    ".DS_Store",
    "tools/drive/",
    "/.claude/",
    "/.scratch/",
    "/HANDOFF.md",
    "/phone-*.png",
    "/ci-pools.json",
    "/privacy-*.json",
    "/corpus-*",
]
EXISTING_UI_RULES = [
    "node_modules",
    "dist",
    "src/api/gen",
    ".reports/",
]

# 要加的 43 条规则：（注释行, [（规则, 只归这条规则管的一个路径）, ...]）。分组、注释、先后都照单子。
ADDED_GROUPS = [
    ("# 放密码和令牌的本机设置", [
        (".env", "skills/lead/.env"),
        (".env.*", ".env.production"),
        (".envrc", "ui/.envrc"),
        (".npmrc", "tools/.npmrc"),
        ("secrets.json", "config/secrets.json"),
        ("credentials.json", "config/credentials.json"),
    ]),
    ("# 密钥和证书", [
        ("*.pem", "certs/server.pem"),
        ("*.key", "certs/server.key"),
        ("*.p12", "a/b/store.p12"),
        ("*.pfx", "cert.pfx"),
        ("id_rsa", ".ssh/id_rsa"),
        ("id_rsa.*", "id_rsa.pub"),
        ("id_ed25519", "id_ed25519"),
        ("id_ed25519.*", "id_ed25519.pub"),
    ]),
    ("# 对话记录、数据库、导出的数据", [
        ("*.jsonl", "transcripts/lead.jsonl"),
        ("*.sqlite", "store/board.sqlite"),
        ("*.sqlite3", "data.sqlite3"),
        ("*.db", "store/orcboard.db"),
        ("*.sql", "store/schema.sql"),
    ]),
    ("# 日志", [
        ("*.log", "watcher.log"),
        ("logs/", "logs/x"),
    ]),
    ("# Python 的环境和缓存", [
        (".venv/", ".venv/pyvenv.cfg"),
        ("venv/", "venv/pyvenv.cfg"),
        (".pytest_cache/", ".pytest_cache/README.md"),
        (".mypy_cache/", ".mypy_cache/CACHEDIR.TAG"),
        (".ruff_cache/", ".ruff_cache/CACHEDIR.TAG"),
        (".coverage", "tests/.coverage"),
        ("htmlcov/", "htmlcov/index.html"),
        ("coverage/", "coverage/lcov.info"),
    ]),
    ("# 编辑器、打补丁、临时目录留下的", [
        (".idea/", ".idea/workspace.xml"),
        (".vscode/", ".vscode/launch.json"),
        ("*.swp", ".board.py.swp"),
        ("*.bak", "board.py.bak"),
        ("*.orig", "watcher.py.orig"),
        ("*.rej", "watcher.py.rej"),
        ("*.tmp", "state.json.tmp"),
        ("tmp/", "tmp/notes.txt"),
        (".cache/", ".cache/orcboard/gitleaks"),
    ]),
    ("# 页面工具在别的目录里跑出来的东西", [
        ("node_modules/", "node_modules/.package-lock.json"),
        ("test-results/", "test-results/.last-run.json"),
        ("playwright-report/", "playwright-report/index.html"),
        (".vite/", ".vite/deps/_metadata.json"),
        ("*.tsbuildinfo", "tools/tsconfig.tsbuildinfo"),
    ]),
]
ADDED_ROWS = [row for _, rows in ADDED_GROUPS for row in rows]

# 验收第一条：这 43 个路径逐个都被忽略。
LOCAL_PATHS = [
    ".env",
    ".env.local",
    "ui/.env",
    "ui/.env.local",
    ".envrc",
    ".npmrc",
    "ui/.npmrc",
    "secrets.json",
    "credentials.json",
    "key.pem",
    "cert.key",
    "id_rsa",
    "data.sqlite",
    "state.db",
    "dump.sql",
    "session.jsonl",
    "server.log",
    "logs/x.log",
    ".venv/x",
    "venv/x",
    ".pytest_cache/x",
    ".mypy_cache/x",
    ".ruff_cache/x",
    ".coverage",
    "htmlcov/x",
    "coverage/x",
    "ui/coverage/x",
    ".idea/x",
    ".vscode/settings.json",
    "x.swp",
    "x.bak",
    "x.orig",
    "x.rej",
    "x.tmp",
    "tmp/x",
    ".cache/x",
    "node_modules/x",
    "test-results/x",
    "playwright-report/x",
    "ui/test-results/x",
    "ui/playwright-report/x",
    "ui/.vite/x",
    "ui/tsconfig.tsbuildinfo",
]

# 验收第三条：原有 15 条规则各管的一个路径 →（哪份忽略文件, 哪条规则）。加了新规则以后照旧归原来那条管。
EXISTING_PATHS = [
    ("x.pyc", ".gitignore", "*.pyc"),
    ("a/__pycache__/x.pyc", ".gitignore", "__pycache__/"),
    (".DS_Store", ".gitignore", ".DS_Store"),
    ("tools/drive/x", ".gitignore", "tools/drive/"),
    (".claude/x", ".gitignore", "/.claude/"),
    (".scratch/x", ".gitignore", "/.scratch/"),
    ("HANDOFF.md", ".gitignore", "/HANDOFF.md"),
    ("phone-1.png", ".gitignore", "/phone-*.png"),
    ("ci-pools.json", ".gitignore", "/ci-pools.json"),
    ("privacy-terms.json", ".gitignore", "/privacy-*.json"),
    ("corpus-x", ".gitignore", "/corpus-*"),
    ("ui/node_modules/x", "ui/.gitignore", "node_modules"),
    ("ui/dist/x", "ui/.gitignore", "dist"),
    ("ui/src/api/gen/x", "ui/.gitignore", "src/api/gen"),
    ("ui/.reports/x", "ui/.gitignore", ".reports/"),
]

# 验收第四条：这 23 个路径逐个都不被忽略。
REPO_PATHS = [
    "README.md",
    "AGENTS.md",
    ".gitignore",
    "ui/.gitignore",
    ".gitleaks.toml",
    ".lead-rebuildable",
    ".github/workflows/ci.yml",
    ".githooks/pre-push",
    "ui/.oxlintrc.json",
    "ui/package.json",
    "ui/src/main.tsx",
    "ui/src/db.ts",
    "ui/src/log.ts",
    "tools/secret_gate.py",
    "tools/env.py",
    "tools/keys.py",
    "config/privacy-examples.txt",
    "docs/testing.md",
    "docs/logs.md",
    "docs/tmp.md",
    "environment.md",
    "data.tsv",
    "skills/lead/HANDOFF.md",
]

_skip_noted = []


def read_ignore(path):
    """一份忽略文件的原文，换行不转换。"""
    return path.read_bytes().decode("utf-8")


def rules_of(text):
    """忽略文件里的规则行：空行和 # 开头的注释行不算，其余原样（不去空白）。"""
    return [line for line in text.split("\n") if line.strip() and not line.startswith("#")]


def groups_after(text, count):
    """跳过最前面的 count 条规则，剩下的内容按注释行分组：[(注释行, [规则, ...]), ...]。
    那 count 条规则之后、第一个注释行之前就出现的规则，归在注释为 None 的一组里。"""
    groups = []
    seen = 0
    for line in text.split("\n"):
        if not line.strip():
            continue
        if line.startswith("#"):
            if seen >= count:
                groups.append((line, []))
            continue
        seen += 1
        if seen <= count:
            continue
        if not groups:
            groups.append((None, []))
        groups[-1][1].append(line)
    return groups


def without_rule(text, rule):
    """忽略文件的原文去掉 rule 这一条规则（整行相等的每一行），别的行不动。"""
    return "".join(line for line in text.splitlines(keepends=True) if line.rstrip("\n") != rule)


def said(verdict):
    """把一次判定说成一句话，用在失败说明里。"""
    if verdict is None:
        return "没有规则管它"
    source, rule = verdict
    return f"归 {source} 的 {rule} 管"


def plain_env():
    """跑 git 用的环境：照当前进程的抄一份，去掉钩子里 git 会设的那几个变量。"""
    env = dict(os.environ)
    for name in GIT_HOOK_VARS:
        env.pop(name, None)
    return env


def checkout_is_git():
    """检出的根下有没有 .git（主检出是目录，工作树是文件）。"""
    return (ROOT / ".git").exists()


class IgnoreListCase(unittest.TestCase):
    """建世界、问 git、逐条核对的家什。每条验收的核对各是一个 check_ 开头的方法：平常的环境核一遍，
    造了全局忽略文件的环境里再照样核一遍。"""

    maxDiff = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gitignore-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.no_global_ignore = self.tmp / "no-global-ignore"
        self.no_global_ignore.write_bytes(b"")
        self.no_template = self.tmp / "no-template"
        self.no_template.mkdir()
        self.env = plain_env()
        self.worlds = 0

    def git(self, *args, cwd, stdin="", ok=(0,)):
        """跑一次 git。每一次都带 `-c core.excludesFile=<空文件>`；退出码不在 ok 里算家什坏了（出错，不算测试没过）。"""
        argv = ["git", "-c", f"core.excludesFile={self.no_global_ignore}", *map(str, args)]
        res = subprocess.run(argv, cwd=cwd, env=self.env, input=stdin, capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=TIMEOUT)
        if res.returncode not in ok:
            raise RuntimeError(f"git 命令失败（{res.returncode}）：{' '.join(argv)}\n{res.stdout}{res.stderr}")
        return res

    def assert_none(self, found, message):
        """found 为空才算过；不为空时失败说明只有 message 这一段，不再把整张表打一遍。"""
        if found:
            self.fail(message)

    def write_root_ignore(self, world, text):
        (world / ".gitignore").write_bytes(text.encode("utf-8"))

    def make_world(self):
        """临时目录里的一个空仓库，带着检出里那两份忽略文件的原样拷贝。"""
        self.assertTrue(ROOT_IGNORE.is_file(), "检出的根目录下没有 .gitignore")
        self.assertTrue(UI_IGNORE.is_file(), "检出里没有 ui/.gitignore")
        self.worlds += 1
        world = self.tmp / f"world-{self.worlds}"
        self.git("init", "-q", "-b", "main", f"--template={self.no_template}", world, cwd=self.tmp)
        (world / "ui").mkdir()
        shutil.copyfile(ROOT_IGNORE, world / ".gitignore")
        shutil.copyfile(UI_IGNORE, world / "ui" / ".gitignore")
        return world

    def verdicts(self, world, paths):
        """world 里每个路径的判定：被忽略时是（忽略文件, 规则），没被忽略时是 None。"""
        paths = list(paths)
        res = self.git("check-ignore", "--no-index", "-v", "-n", "-z", "--stdin", cwd=world,
                       stdin="".join(f"{path}\0" for path in paths), ok=(0, 1))
        fields = res.stdout.split("\0")
        if fields[-1] != "" or len(fields) != 4 * len(paths) + 1:
            raise RuntimeError(f"git check-ignore 的输出对不上问的 {len(paths)} 个路径：{res.stdout!r}")
        found = {}
        for source, _line, rule, path in zip(*[iter(fields[:-1])] * 4):
            found[path] = (source, rule) if rule and not rule.startswith("!") else None
        if sorted(found) != sorted(set(paths)):
            raise RuntimeError(f"git check-ignore 答的路径和问的不一样：{sorted(found)} / {sorted(set(paths))}")
        return found

    def check_local_paths(self, world):
        """验收第一条：43 个本机路径逐个都被忽略。"""
        self.assertEqual(len(LOCAL_PATHS), 43)
        self.assertEqual(len(set(LOCAL_PATHS)), 43)
        got = self.verdicts(world, LOCAL_PATHS)
        missed = [path for path in LOCAL_PATHS if got[path] is None]
        self.assert_none(missed, f"{len(LOCAL_PATHS)} 个本机路径里有 {len(missed)} 个没被忽略：{'、'.join(missed)}")

    def check_added_rules_alone(self, world):
        """验收第二条：新加的 43 条规则每一条都有一个只归它一条管的路径。三步都过才算：规则在根目录 .gitignore 里
        正好出现一次；配给它的路径归它管；从忽略文件里只删掉这一条（别的都留着），那个路径就没有规则管了。"""
        self.assertEqual(len(ADDED_ROWS), 43)
        self.assertEqual(len({rule for rule, _ in ADDED_ROWS}), 43)
        self.assertEqual(len({path for _, path in ADDED_ROWS}), 43)
        text = read_ignore(ROOT_IGNORE)
        rules = rules_of(text)
        got = self.verdicts(world, [path for _, path in ADDED_ROWS])
        mutant = self.make_world()
        problems = []
        for rule, path in ADDED_ROWS:
            if rules.count(rule) != 1:
                problems.append(f"{rule}：根目录 .gitignore 里应当正好有这 1 条，现有 {rules.count(rule)} 条")
                continue
            if got[path] != (".gitignore", rule):
                problems.append(f"{rule}：{path} 应当归它管，实际{said(got[path])}")
                continue
            self.write_root_ignore(mutant, without_rule(text, rule))
            left = self.verdicts(mutant, [path])[path]
            if left is not None:
                problems.append(f"{rule}：删掉它以后 {path} 还{said(left)}，这个路径不是只归它一条管")
        self.assert_none(problems, f"新加的 43 条规则里有 {len(problems)} 条不成立：\n" + "\n".join(problems))

    def check_existing_paths(self, world):
        """验收第三条：原有 15 条规则管的路径照旧被忽略，还是归原来那条规则管。"""
        self.assertEqual(len(EXISTING_PATHS), 15)
        self.assertEqual(sorted(rule for _, source, rule in EXISTING_PATHS if source == ".gitignore"),
                         sorted(EXISTING_ROOT_RULES))
        self.assertEqual(sorted(rule for _, source, rule in EXISTING_PATHS if source == "ui/.gitignore"),
                         sorted(EXISTING_UI_RULES))
        got = self.verdicts(world, [path for path, _, _ in EXISTING_PATHS])
        problems = [f"{path}：应当归 {source} 的 {rule} 管，实际{said(got[path])}"
                    for path, source, rule in EXISTING_PATHS if got[path] != (source, rule)]
        self.assert_none(problems, "原有规则管的路径变了：\n" + "\n".join(problems))

    def check_repo_paths(self, world):
        """验收第四条：23 个仓库里正常的路径逐个都不被忽略。"""
        self.assertEqual(len(REPO_PATHS), 23)
        self.assertEqual(len(set(REPO_PATHS)), 23)
        got = self.verdicts(world, REPO_PATHS)
        problems = [f"{path}：{said(got[path])}" for path in REPO_PATHS if got[path] is not None]
        self.assert_none(problems, "不该被忽略的路径被忽略了：\n" + "\n".join(problems))

    def check_tracked_files(self):
        """验收第五条：当前检出里，没有一个已经进了仓库的文件被仓库自己的忽略规则对上。"""
        res = self.git("ls-files", "-ci", "--exclude-per-directory=.gitignore", "-z", cwd=ROOT)
        hit = [path for path in res.stdout.split("\0") if path]
        self.assert_none(hit, f"已经进了仓库的文件里有 {len(hit)} 个被忽略规则对上了：{'、'.join(hit)}")


class IgnoreFileTextTest(unittest.TestCase):
    """两份忽略文件写了什么（只读文字，不问 git）。"""

    maxDiff = None

    def test_existing_rules_stay_first_and_unchanged(self):
        """不变式：现有 15 条规则一条不删、不改。根目录的 11 条还在最前面，先后和写法不变；ui/.gitignore 还是那 4 条，
        没有多也没有少（这张单不动它）。"""
        self.assertEqual(rules_of(read_ignore(ROOT_IGNORE))[:len(EXISTING_ROOT_RULES)], EXISTING_ROOT_RULES,
                         "根目录 .gitignore 最前面应当还是原有的 11 条")
        self.assertEqual(rules_of(read_ignore(UI_IGNORE)), EXISTING_UI_RULES, "ui/.gitignore 应当还是原有的 4 条")

    def test_added_rules_follow_the_existing_ones_in_the_listed_groups(self):
        """要做的事第一条：原有 11 条之后接着就是那 43 条，分成 7 组，每组上面是单子里写的那行注释，
        规则的先后和写法照单子，没有多出来的规则。"""
        self.assertEqual(sum(len(rows) for _, rows in ADDED_GROUPS), 43)
        want = [(comment, [rule for rule, _ in rows]) for comment, rows in ADDED_GROUPS]
        got = groups_after(read_ignore(ROOT_IGNORE), len(EXISTING_ROOT_RULES))
        self.assertEqual(got, want, "根目录 .gitignore 原有 11 条之后的内容，应当是单子里那 7 组、43 条规则")

    def test_no_rule_is_an_exception(self):
        """不变式：不加例外规则（`!` 开头的）。"""
        for name, path in ((".gitignore", ROOT_IGNORE), ("ui/.gitignore", UI_IGNORE)):
            with self.subTest(name):
                exceptions = [rule for rule in rules_of(read_ignore(path)) if rule.startswith("!")]
                self.assertEqual(exceptions, [], f"{name} 里有例外规则")


class IgnoreVerdictTest(IgnoreListCase):
    """验收前五条，在平常的环境里各核一遍。"""

    def test_the_43_local_paths_are_ignored(self):
        """验收：`.env`、`key.pem`、`session.jsonl`、`state.db`、`node_modules/x` 等 43 个路径逐个都被忽略。"""
        self.check_local_paths(self.make_world())

    def test_every_added_rule_alone_covers_a_path(self):
        """验收：新加的 43 条规则每一条至少有一个路径只被它一条管住，删掉任何一条都有测试变红。"""
        self.check_added_rules_alone(self.make_world())

    def test_paths_under_the_existing_rules_stay_ignored(self):
        """验收：现有 15 条规则管的路径照旧被忽略。"""
        self.check_existing_paths(self.make_world())

    def test_ordinary_repository_paths_are_not_ignored(self):
        """验收：`README.md`、`ui/src/db.ts`、`tools/env.py`、`docs/logs.md` 等 23 个路径逐个都不被忽略。"""
        self.check_repo_paths(self.make_world())

    def test_no_tracked_file_of_this_checkout_matches_a_rule(self):
        """验收和不变式：在当前检出里跑 `git ls-files -ci --exclude-per-directory=.gitignore`，输出为空，
        也就是没有加会对上已经进了仓库的文件的规则。当前目录不是 git 检出时跳过，并写明原因。"""
        if not checkout_is_git():
            note = (f"{ROOT.name} 的根下没有 .git，不是 git 检出，问不了哪些文件已经进了仓库；"
                    "跳过「已经进了仓库的文件没有被忽略规则对上」这一条，其余各条照常核")
            if not _skip_noted:
                _skip_noted.append(True)
                print(f"\ntest_gitignore: {note}", file=sys.stderr)
            self.skipTest(note)
        self.check_tracked_files()


class GlobalIgnoreTest(IgnoreListCase):
    """验收最后一条：全局忽略文件里写一行 README.md 时，上面各条的结果不变。全局忽略文件由测试自己造，
    用环境变量指过去；三种指法各一例。"""

    def use_global_ignore(self, how):
        """造一份只写着 README.md 的全局忽略文件，再造一份把 core.excludesFile 指向它的全局设置，照 how 说的环境变量
        让 git 读到这份设置。之后本例所有 git 调用都在这个环境里跑。返回全局忽略文件的路径。"""
        listed = self.tmp / "global-ignore"
        listed.write_text("README.md\n", encoding="utf-8")
        home = self.tmp / "home"
        home.mkdir()
        env = plain_env()
        for name in GLOBAL_CONFIG_VARS:
            env.pop(name, None)
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["HOME"] = str(home)
        if how == "GIT_CONFIG_GLOBAL":
            config = self.tmp / "global.gitconfig"
            env["GIT_CONFIG_GLOBAL"] = str(config)
        elif how == "XDG_CONFIG_HOME":
            config = self.tmp / "xdg" / "git" / "config"
            env["XDG_CONFIG_HOME"] = str(self.tmp / "xdg")
        elif how == "HOME":
            config = home / ".gitconfig"
        else:
            raise ValueError(how)
        config.parent.mkdir(parents=True, exist_ok=True)
        if how != "GIT_CONFIG_GLOBAL":
            # 没设 core.excludesFile 时 git 默认去读的那个位置也放一份。
            default = (self.tmp / "xdg" if how == "XDG_CONFIG_HOME" else home / ".config") / "git" / "ignore"
            default.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(listed, default)
        self.env = env
        self.git("config", "--file", config, "core.excludesFile", listed, cwd=self.tmp)
        return listed

    def assert_global_ignore_is_live(self, world, listed):
        """对照：在这个环境里 git 确实读到了那份全局设置（core.excludesFile 的各个来源里有一个是文件，值是造出来的
        全局忽略文件），而命令行上带的那一项排在最后、说了算。前一半不成立，后面的「结果不变」就是空话。"""
        res = self.git("config", "--show-origin", "-z", "--get-all", "core.excludesFile", cwd=world)
        fields = res.stdout.split("\0")
        pairs = list(zip(fields[0::2], fields[1::2]))
        from_files = [value for origin, value in pairs if origin.startswith("file:")]
        self.assertIn(str(listed), from_files, f"git 没有从全局设置里读到造出来的全局忽略文件：{pairs}")
        self.assertEqual(pairs[-1], ("command line:", str(self.no_global_ignore)),
                         f"core.excludesFile 最后生效的应当是命令行上带的空文件：{pairs}")

    def check_everything_under_a_global_ignore(self, how):
        listed = self.use_global_ignore(how)
        world = self.make_world()
        self.assert_global_ignore_is_live(world, listed)
        # README.md 在 23 个不该被忽略的路径里：全局忽略没挡住的话，这一条先红。
        self.check_repo_paths(world)
        self.check_existing_paths(world)
        if checkout_is_git():
            self.check_tracked_files()
        self.check_local_paths(world)
        self.check_added_rules_alone(world)

    def test_results_hold_when_GIT_CONFIG_GLOBAL_points_at_a_global_ignore(self):
        """验收：环境变量 GIT_CONFIG_GLOBAL 指向的全局设置里有全局忽略文件（写着 README.md）时，各条结果不变。"""
        self.check_everything_under_a_global_ignore("GIT_CONFIG_GLOBAL")

    def test_results_hold_when_XDG_CONFIG_HOME_holds_a_global_ignore(self):
        """验收：环境变量 XDG_CONFIG_HOME 下的 git/config 和 git/ignore 带着全局忽略（写着 README.md）时，各条结果不变。"""
        self.check_everything_under_a_global_ignore("XDG_CONFIG_HOME")

    def test_results_hold_when_HOME_holds_a_global_ignore(self):
        """验收：环境变量 HOME 下的 .gitconfig 和 .config/git/ignore 带着全局忽略（写着 README.md）时，各条结果不变。"""
        self.check_everything_under_a_global_ignore("HOME")


class AddEverythingTest(IgnoreListCase):
    """要解决的问题本身：检出里碰巧有本机文件时，用「全部加进去」的写法提交，它们不会被带进去。
    这两例走真的 `git add`：四张表里的每个路径都在临时仓库里建成文件，再看暂存区。"""

    def staged_after(self, *add_args):
        world = self.make_world()
        paths = [path for _, path in ADDED_ROWS] + LOCAL_PATHS + [path for path, _, _ in EXISTING_PATHS] + REPO_PATHS
        for path in dict.fromkeys(paths):
            if path in (".gitignore", "ui/.gitignore"):
                continue  # 这两份是检出里忽略文件的原样拷贝，不改写
            target = world / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"{path}\nplaceholder written by tests/test_gitignore.py in a temporary repository\n",
                              encoding="utf-8")
        self.git("add", *add_args, cwd=world)
        res = self.git("ls-files", "-z", cwd=world)
        return sorted(path for path in res.stdout.split("\0") if path)

    def assert_only_repo_paths_staged(self, staged):
        want = sorted(REPO_PATHS)
        extra = [path for path in staged if path not in want]
        missing = [path for path in want if path not in staged]
        self.assert_none(extra + missing,
                         f"暂存区应当正好是那 23 个仓库里正常的路径。\n不该进却进了的 {len(extra)} 个：{'、'.join(extra)}\n"
                         f"该进却没进的 {len(missing)} 个：{'、'.join(missing)}")

    def test_git_add_dash_A_leaves_local_files_out(self):
        """`git add -A` 以后，暂存区里只有 23 个仓库里正常的路径；本机的私人文件和工具产物一个都没进。"""
        self.assert_only_repo_paths_staged(self.staged_after("-A"))

    def test_git_add_dot_leaves_local_files_out(self):
        """`git add .` 以后，暂存区里只有 23 个仓库里正常的路径；本机的私人文件和工具产物一个都没进。"""
        self.assert_only_repo_paths_staged(self.staged_after("."))


if __name__ == "__main__":
    unittest.main()
