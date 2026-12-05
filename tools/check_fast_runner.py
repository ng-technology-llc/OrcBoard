"""快速检查：只跑受本次改动影响的测试和始终要跑的快检。

用法（由 tools/check-fast.sh 调用）：
  check_fast_runner.py                   提交前（读暂存区改动）
  check_fast_runner.py <from>..<to>      检查指定提交范围
"""

import importlib.util
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# ── 始终要跑的快检 ──────────────────────────────────────────────
# 导入检查（check.sh 开头的 ast 扫描）、check_copy、契约自检、接口清单与拷贝比对——这些本来就快。
ALWAYS_CHECKS = [
    "import_scan",          # 测试文件不能读本地路径
    "check_copy",           # 文字用词防回退
    "contract_self",        # 契约自检
    "contract_manifest",    # 接口清单比对
    "lead_contract_copy",   # 接口说明拷贝比对
    "check_ruff",           # 后台 Python 的 ruff 检查，只拦新增（#1415，只查改到的 .py）
    "check_test_timing",    # 测试 <1s 真实等待 AST 检查
]

# ── 只改文档 → 只跑两项契约同步比对，跳过其余检查和测试 ─────────
DOC_ONLY_EXTENSIONS = {".md", ".scratch", ".txt"}

# ── 文件本身不是模块、但测试它的是某个测试文件 ─────────────────────
# 按文件名匹配找不到对应测试时，用这张表指明测试文件。
FILE_TEST_ALIASES = {
    "tools/check_fast_runner.py": ["tests/test_check_fast.py", "tests/test_check_fast_lead.py"],
    "tools/test_deps.py": ["tests/test_check_fast.py", "tests/test_check_fast_lead.py"],
    "tools/get_gitleaks.py": ["tests/test_get_gitleaks.py"],
    "tools/secret_gate.py": ["tests/test_secret_gate.py"],
    ".githooks/pre-commit": ["tests/test_check_fast.py", "tests/test_secret_gate.py"],
    ".githooks/pre-push": ["tests/test_secret_gate.py"],
    "tools/perf_budget.json": ["tests/test_perf_budget.py"],
    "tools/ci-tested-tree.mjs": ["tests/test_ci_plan.py"],
    "common/beats.py": ["tests/test_liveness.py", "tests/test_health_api.py"],
    "jobs/liveness.py": ["tests/test_liveness.py"],
    "web/health.py": ["tests/test_health_api.py"],
    "orcboard": ["tests/test_orcboard_lead_guard.py"],
    "tools/test_timing_baseline.json": ["tests/test_check_test_timing.py"],
}

# ── 公共模块：改了它时要跑的测试文件集合 ──────────────────────────
# 这些模块被多处引用，不能只凭文件名匹配单个测试文件。
# 映射的值是测试文件的 stem（不含 test_ 前缀和 .py 后缀）。
BROAD_MODULES = {
    "board.py": [
        "board", "board_assembly", "contract_board_output",
        "contract_degrade", "contract_fix",
    ],
    "domain/asks.py": [
        "board", "board_assembly", "contract_board_output",
        "contract_degrade", "contract_fix",
    ],
    "domain/ask_cards.py": [
        "board", "board_assembly", "contract_board_output",
        "contract_degrade", "contract_fix",
    ],
    "domain/workers.py": [
        "board", "board_assembly", "contract_board_output",
        "contract_degrade", "contract_fix",
    ],
    "domain/issues.py": [
        "board", "board_assembly", "contract_board_output",
        "contract_degrade", "contract_fix",
    ],
    "domain/glance.py": [
        "board", "board_assembly", "contract_board_output",
        "contract_degrade", "contract_fix",
    ],
    "domain/lead.py": [
        "board", "board_assembly", "contract_board_output",
        "contract_degrade", "contract_fix",
    ],
    "domain/requests.py": [
        "board", "board_assembly", "contract_board_output",
        "contract_degrade", "contract_fix",
    ],
    "store/tracker.py": [
        "board", "board_assembly", "contract_board_output",
        "contract_degrade", "contract_fix",
    ],
    "store/db.py": [
        "store_db", "auto_notify", "000_state_isolation", "readonly",
    ],
    "server.py": [
        "server", "direct_endpoint", "request_host",
        "static", "remote_access",
    ],
    "web/handler.py": [
        "server", "direct_endpoint", "request_host",
        "static", "remote_access", "health_api",
    ],
    "web/access.py": [
        "server", "direct_endpoint", "request_host",
        "static", "remote_access",
    ],
    "web/static.py": [
        "server", "direct_endpoint", "request_host",
        "static", "remote_access",
    ],
    "web/app.py": [
        "server", "direct_endpoint", "request_host",
        "static", "remote_access",
    ],
    "web/views.py": [
        "server", "direct_endpoint", "request_host",
        "static", "remote_access",
    ],
    "jobs/poll.py": [
        "server", "direct_endpoint", "request_host",
        "static", "remote_access", "poll_savings", "liveness",
    ],
    "jobs/locate.py": [
        "poll_savings", "transcripts",
    ],
    "jobs/timing.py": [
        "timing_log",
    ],
    "jobs/lead_reads.py": [
        "server", "direct_endpoint", "request_host",
        "static", "remote_access",
    ],
    "jobs/owner.py": [
        "server", "direct_endpoint", "request_host",
        "static", "remote_access",
    ],
    "act/send.py": [
        "server", "direct_endpoint", "request_host",
        "static", "remote_access",
    ],
    "infer.py": [
        "infer", "inferred_wait", "inferred_ask_questions_file",
        "infer_issue_link", "infer_issue_titles",
    ],
    "collect/transcript_formats.py": [
        "transcripts", "lead_reply_format",
    ],
    "collect/transcript_locate.py": [
        "transcripts", "lead_reply_format",
    ],
    "collect/transcript_progress.py": [
        "transcripts", "lead_reply_format",
    ],
    "collect/transcript_reader.py": [
        "transcripts", "lead_reply_format",
    ],
    "domain/chat.py": [
        "transcripts", "lead_reply_format",
    ],
    "domain/question_text.py": [
        "transcripts", "lead_reply_format",
    ],
    "domain/lead_asks.py": [
        "transcripts", "lead_reply_format",
    ],
    "domain/owner_answers.py": [
        "transcripts", "lead_reply_format",
    ],
    "watcher.py": [
        "watchdog_before_first_read", "watchdog_status",
        "background_wake", "background_status", "background_tasks",
    ],
}


def changed_files(commit_range: str | None) -> list[str]:
    """返回改动的文件路径列表（相对于仓库根目录）。"""
    if commit_range:
        # 指定提交范围
        parts = commit_range.split("..", 1)
        if len(parts) != 2:
            print(f"check-fast: 提交范围格式应为 <from>..<to>，收到 {commit_range!r}", file=sys.stderr)
            sys.exit(1)
        result = subprocess.run(
            ["git", "diff", "--name-only", "--no-renames", parts[0], parts[1]],
            capture_output=True, text=True, cwd=ROOT,
        )
    else:
        # 提交前：读已暂存的文件
        result = subprocess.run(
            ["git", "diff", "--name-only", "--no-renames", "--cached"],
            capture_output=True, text=True, cwd=ROOT,
        )
        if result.returncode != 0:
            print(f"check-fast: git diff --cached failed: {result.stderr.strip()}", file=sys.stderr)
            sys.exit(1)
        staged = result.stdout.strip().splitlines()
        # 也检查未暂存但已修改的文件（工作树改动）
        result2 = subprocess.run(
            ["git", "diff", "--name-only", "--no-renames", "HEAD"],
            capture_output=True, text=True, cwd=ROOT,
        )
        unstaged = result2.stdout.strip().splitlines() if result2.returncode == 0 else []
        return list(dict.fromkeys(staged + unstaged))  # 去重保序
    if result.returncode != 0:
        print(f"check-fast: git diff failed: {result.stderr.strip()}", file=sys.stderr)
        sys.exit(1)
    return result.stdout.strip().splitlines()


def is_doc_only(files: list[str]) -> bool:
    """只改了文档、.md、.scratch。"""
    return all(
        Path(f).suffix in DOC_ONLY_EXTENSIONS
        for f in files
    )


def _load_test_deps():
    """从当前 ROOT 载入 tools/test_deps.py；缺失时返回 None。"""
    deps_path = ROOT / "tools" / "test_deps.py"
    if not deps_path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("check_fast_test_deps", deps_path)
    if spec is None or spec.loader is None:
        return None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _add_all_root_tests(test_files: dict[str, str], tests_dir: Path, reason: str) -> None:
    """将 tests/test_*.py 全部加入待跑测试集合。"""
    for t_path in sorted(tests_dir.glob("test_*.py")):
        if t_path.is_file():
            test_files[t_path.relative_to(ROOT).as_posix()] = reason


def select_tests(files: list[str]) -> tuple[list[str], list[str]]:
    """根据改动文件选出需要跑的测试文件路径和跳过原因。

    返回 (test_files, reasons)。
    """
    test_files: dict[str, str] = {}  # path -> reason
    reasons: list[str] = []
    support_files: list[str] = []
    tests_dir = ROOT / "tests"

    for f in files:
        p = Path(f)

        # 0. 有指定测试文件的特殊文件
        if f in FILE_TEST_ALIASES:
            for t in FILE_TEST_ALIASES[f]:
                if (ROOT / t).is_file():
                    test_files[t] = f"改了 {f}"
            continue

        # 1. 改的就是测试文件 → 跑它自己（已被删除的不进测试集合）
        if f.startswith("tests/test_") and f.endswith(".py"):
            if (ROOT / f).is_file():
                test_files[f] = f"改了测试文件 {f}"
            else:
                reasons.append(f"测试文件 {f} 已被删除，其余由 CI 的整套把关")
            continue

        # 2a. 改了 tests/lead/ → 不拉入全量根测试（交由 check-fast.sh 领队分支和 CI 处理）
        if f.startswith("tests/lead/"):
            reasons.append(f"改了领队测试路径 {f}，跳过全量根测试（交由 check-fast.sh 领队分支和 CI 处理）")
            continue

        # 2b. 改了 tests/support/ → 暂记后按 AST 传递引用选测
        if f.startswith("tests/support/"):
            support_files.append(f)
            continue

        # 2c. 改了 tests/__init__.py、tests/_*.py 或其他 tests/ 非测试文件 → 跑所有根测试
        if f.startswith("tests/"):
            reasons.append(f"改了 {f}，跑全部测试")
            _add_all_root_tests(test_files, tests_dir, f"改了 {f}")
            continue

        # 3. 改了 tools/ 下的文件
        if f.startswith("tools/"):
            stem = p.stem.replace("-", "_").replace(".", "_")
            # 找匹配的测试
            candidates = sorted(tests_dir.glob(f"test_{stem}*.py"))
            if candidates:
                for c in candidates:
                    rel = str(c.relative_to(ROOT))
                    if (ROOT / rel).is_file():
                        test_files[rel] = f"改了 {f}"
            elif p.name == "check_copy.py":
                for pattern in ["test_check_copy*.py"]:
                    for c in sorted(tests_dir.glob(pattern)):
                        rel = str(c.relative_to(ROOT))
                        if (ROOT / rel).is_file():
                            test_files[rel] = f"改了 {f}"
            else:
                reasons.append(f"改了 {f}，没有对应测试文件，其余由 CI 的整套把关")
            continue

        # 4. 改了根目录的 .py 模块
        if p.suffix == ".py" and "/" not in f:
            module_name = p.stem
            # 检查是否是公共模块
            if f in BROAD_MODULES:
                for test_stem in BROAD_MODULES[f]:
                    test_path = f"tests/test_{test_stem}.py"
                    if (ROOT / test_path).is_file():
                        test_files[test_path] = f"改了公共模块 {f}"
                reasons.append(f"改了公共模块 {f}，跑直接相关的测试文件集合，其余由 CI 的整套把关")
                continue
            else:
                # 按 test_<module>*.py 匹配
                candidates = sorted(tests_dir.glob(f"test_{module_name}*.py"))
                if candidates:
                    for c in candidates:
                        rel = str(c.relative_to(ROOT))
                        if (ROOT / rel).is_file():
                            test_files[rel] = f"改了 {f}"
                else:
                    reasons.append(f"改了 {f}，没有对应测试文件，其余由 CI 的整套把关")
            continue

        # 4b. 改了子包下的 .py 模块（common/, collect/, domain/, store/, jobs/, act/, web/, ai/）
        subpackages = {"common", "collect", "domain", "store", "jobs", "act", "web", "ai"}
        if p.suffix == ".py" and len(p.parts) > 1 and p.parts[0] in subpackages:
            pkg = p.parts[0]
            mod = p.stem
            if f in BROAD_MODULES:
                for test_stem in BROAD_MODULES[f]:
                    test_path = f"tests/test_{test_stem}.py"
                    if (ROOT / test_path).is_file():
                        test_files[test_path] = f"改了公共模块 {f}"
                reasons.append(f"改了公共模块 {f}，跑直接相关的测试文件集合，其余由 CI 的整套把关")
                continue

            patterns = [
                re.compile(rf"\bimport\s+{pkg}\.{mod}\b"),
                re.compile(rf"\bfrom\s+{pkg}\.{mod}\s+import\b"),
                re.compile(rf"\bfrom\s+{pkg}\s+import\s+[^#\n]*\b{mod}\b"),
            ]
            for tf in sorted(tests_dir.glob("test_*.py")):
                rel = str(tf.relative_to(ROOT))
                try:
                    content = tf.read_text(encoding="utf-8")
                    if any(pat.search(content) for pat in patterns):
                        test_files[rel] = f"引用了 {f}"
                except OSError:
                    pass
            reasons.append(f"改了子包模块 {f}，选出引用它的测试文件集合，其余由 CI 的整套把关")
            continue

        # 5. 改了前端文件（index.html, static/, ui/）
        if f == "index.html" or f.startswith("static/") or f.startswith("ui/"):
            # 前端文件不影响 Python 测试
            reasons.append(f"改了 {f}，前端改动由 CI 的 Playwright 把关")
            continue

        # 6. 改了配置文件
        if f.startswith("config/"):
            stem = p.stem.replace("-", "_")
            candidates = sorted(tests_dir.glob(f"test_*{stem}*.py"))
            if candidates:
                for c in candidates:
                    rel = str(c.relative_to(ROOT))
                    if (ROOT / rel).is_file():
                        test_files[rel] = f"改了 {f}"
            else:
                reasons.append(f"改了 {f}，没有对应测试文件，其余由 CI 的整套把关")
            continue

        # 7. 改了 .github/ / docs/ / 其他
        if p.suffix in DOC_ONLY_EXTENSIONS:
            continue  # 纯文档，跳过
        reasons.append(f"改了 {f}，其余由 CI 的整套把关")

    if support_files:
        deps_mod = _load_test_deps()
        label = "、".join(support_files)
        if deps_mod is None:
            reasons.append(f"改了 {label}（缺少 tools/test_deps.py），跑全部根测试")
            _add_all_root_tests(test_files, tests_dir, f"改了 {label}")
        else:
            selection = deps_mod.select_dependents(support_files, root=ROOT)
            if selection.fallback:
                reasons.append(f"改了 {label}，无法按引用收窄，跑全部根测试")
                _add_all_root_tests(test_files, tests_dir, f"改了 {label}")
            elif selection.root_tests:
                reasons.append(
                    f"改了 {label}，选出传递引用它的 {len(selection.root_tests)} 个根测试文件，其余由 CI 的整套把关"
                )
                for t in selection.root_tests:
                    if (ROOT / t).is_file():
                        test_files[t] = f"引用了 {label}"
            else:
                reasons.append(f"改了 {label}，无根测试引用，跳过全量根测试，其余由 CI 的整套把关")

    # 保证选出的集合每一项都是磁盘上真实存在的测试文件（整套测试的子集）
    valid_tests = [t for t in sorted(test_files.keys()) if (ROOT / t).is_file()]
    return valid_tests, reasons


def run_import_scan(python: str) -> bool:
    """check.sh 开头的 ast 扫描：测试文件不能读本地路径。"""
    script = r'''
import ast
import sys
from pathlib import Path

bad_prefixes = (".scratch", "/Users/")
violations = []

for path in sorted(Path("tests").rglob("*.py")):
    if "__pycache__" in path.parts:
        continue
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (OSError, SyntaxError) as exc:
        sys.stderr.write(f"check-fast: {path}: {exc}\n")
        raise SystemExit(1)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
        if name not in {"Path", "open"} or not node.args:
            continue
        arg = node.args[0]
        if (
            isinstance(arg, ast.Constant)
            and isinstance(arg.value, str)
            and arg.value.startswith(bad_prefixes)
        ):
            violations.append((path, node.lineno, arg.value))

if violations:
    sys.stderr.write("check-fast: tests read uncommitted local paths:\n")
    for path, lineno, value in violations:
        sys.stderr.write(f"  {path}:{lineno}: {value!r}\n")
    raise SystemExit(1)
'''
    result = subprocess.run([python, "-I", "-c", script], cwd=ROOT)
    return result.returncode == 0


def _run_tool(python: str, rel_path: str, *args: str) -> bool:
    """运行仓库内检查脚本；脚本不存在时返回 True。"""
    script = ROOT / rel_path
    if not script.exists():
        return True
    result = subprocess.run([python, "-I", str(script), *args], cwd=ROOT)
    return result.returncode == 0


def run_check_copy(python: str) -> bool:
    """跑 tools/check_copy.py。"""
    return _run_tool(python, "tools/check_copy.py")


def run_contract_self(python: str) -> bool:
    """跑 tools/contract_check.py --self-test。"""
    return _run_tool(python, "tools/contract_check.py", "--self-test")


def run_contract_manifest(python: str) -> bool:
    """跑 docs/contract/schemas/endpoints/_collect.py --check。"""
    return _run_tool(python, "docs/contract/schemas/endpoints/_collect.py", "--check")


def run_lead_contract_copy(python: str) -> bool:
    """跑 tools/lead_contract_copy.py --check。"""
    return _run_tool(python, "tools/lead_contract_copy.py", "--check")


def run_check_ruff(python: str, files: list[str]) -> bool:
    """跑 tools/check_ruff.py，只查本次改到的 .py（基线只拦新增，#1415）。"""
    py_files = [f for f in files if f.endswith(".py") and (ROOT / f).is_file()]
    check_ruff_tool = ROOT / "tools" / "check_ruff.py"
    if not py_files or not check_ruff_tool.is_file():
        return True
    result = subprocess.run(
        [python, "-I", str(check_ruff_tool), "--files", *py_files], cwd=ROOT,
    )
    return result.returncode == 0


def run_test_timing(python: str) -> bool:
    """跑 tools/check_test_timing.py。"""
    return _run_tool(python, "tools/check_test_timing.py")


def layers_check_needed(files: list[str]) -> bool:
    """判断是否需要跑分层检查。"""
    subpackages = {"common", "collect", "domain", "store", "jobs", "act", "web", "ai"}
    for f in files:
        p = Path(f)
        if p.suffix == ".py" and ("/" not in f or p.parts[0] in subpackages):
            return True
        if f.startswith("orc/"):
            return True
        if f.startswith("skills/lead/scripts/") and p.suffix == ".py":
            return True
        if f in {"orcboard", "tools/check_layers.py"}:
            return True
        if f.startswith("tools/layers_baseline/"):
            return True
    return False


def run_check_layers(python: str) -> bool:
    """跑 tools/check_layers.py。"""
    return _run_tool(python, "tools/check_layers.py")


def get_move_allow_targets() -> dict[Path, tuple[str, list[str]]]:
    allow_dir = ROOT / "tools" / "move_allow"
    targets: dict[Path, tuple[str, list[str]]] = {}
    if not allow_dir.is_dir():
        return targets
    for p in sorted(allow_dir.glob("*.txt")):
        header = ""
        try:
            for line in p.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line.startswith("# base "):
                    header = line
                    break
        except OSError:
            continue
        if header:
            parts = header[len("# base ") :].split()
            if len(parts) >= 3 and parts[1] == "files":
                base_sha = parts[0]
                target_files = parts[2:]
                targets[p] = (base_sha, target_files)
    return targets


def run_tests(python: str, test_files: list[str]) -> bool:
    """跑选出的测试文件。"""
    if not test_files:
        return True

    shards_script = ROOT / "tools" / "run_py_shards.py"
    if shards_script.is_file() and len(test_files) > 1:
        cmd = [python, str(shards_script), *test_files, "-v"]
    else:
        cmd = [python, "-m", "unittest"] + test_files + ["-v"]

    tmp_base = os.environ.get("TMPDIR") or None
    with tempfile.TemporaryDirectory(prefix="orcboard-tests.", dir=tmp_base) as test_home:
        env = os.environ.copy()
        env["HOME"] = test_home
        env["ORCBOARD_TEST_HOME"] = test_home
        env["ORCBOARD_STATE"] = f"{test_home}/.local/state/orcboard/state.json"

        result = subprocess.run(cmd, cwd=ROOT, env=env)
        return result.returncode == 0


def main() -> None:
    commit_range = sys.argv[1] if len(sys.argv) > 1 else None
    python = sys.executable

    files = changed_files(commit_range)

    if not files:
        print("check-fast: 没有改动的文件，跳过。")
        return

    print(f"check-fast: 检测到 {len(files)} 个改动文件")

    # 两项契约比对放在 is_doc_only 之前：只改了 docs/contract/*.md 也必须校验同步。
    failed = False
    for name, check_fn in (
        ("contract_manifest", run_contract_manifest),
        ("lead_contract_copy", run_lead_contract_copy),
    ):
        if not check_fn(python):
            print(f"check-fast: FAIL {name}", file=sys.stderr)
            failed = True

    # 改了分层检查覆盖的文件或规则本身时跑分层检查。
    # 放在 is_doc_only 之前：基线文件是 .txt，只改基线也要查。
    if layers_check_needed(files):
        print("check-fast: 跑分层检查...")
        if not run_check_layers(python):
            print("check-fast: FAIL check_layers", file=sys.stderr)
            failed = True

    # 只改了文档 → 跑完两项比对，其余检查与测试跳过
    if is_doc_only(files):
        if failed:
            sys.exit(1)
        print("check-fast: 只改了文档，跳过测试。")
        return

    test_files, reasons = select_tests(files)

    # 始终要跑的快检（其余项）
    print("check-fast: 跑始终检查...")
    if not run_import_scan(python):
        print("check-fast: FAIL import_scan", file=sys.stderr)
        failed = True
    if not run_check_copy(python):
        print("check-fast: FAIL check_copy", file=sys.stderr)
        failed = True
    if not run_contract_self(python):
        print("check-fast: FAIL contract_self", file=sys.stderr)
        failed = True
    if not run_check_ruff(python, files):
        print("check-fast: FAIL check_ruff", file=sys.stderr)
        failed = True
    if not run_test_timing(python):
        print("check-fast: FAIL check_test_timing", file=sys.stderr)
        failed = True

    # 改了 tools/move_allow/ 或 --files 列的文件时跑搬家核对
    move_targets = get_move_allow_targets()
    diff_base = "origin/main"
    res_base = subprocess.run(["git", "rev-parse", "--verify", "origin/main"], capture_output=True, cwd=ROOT)
    if res_base.returncode != 0:
        diff_base = "main"

    for allow_file, (base_sha, target_files) in move_targets.items():
        rel_allow = str(allow_file.relative_to(ROOT))
        in_base = (
            subprocess.run(
                ["git", "cat-file", "-e", f"{diff_base}:{rel_allow}"],
                capture_output=True,
                cwd=ROOT,
            ).returncode
            == 0
        )
        # 已并入基准分支的历史放行单，未被本次修改时不重复跑
        if in_base and rel_allow not in files:
            continue
        should_run = rel_allow in files or any(tf in files for tf in target_files)
        if should_run:
            print(f"check-fast: 跑搬家核对 {rel_allow}...")
            cmd = [python, "-I", "tools/check_move.py", "--base", base_sha, "--files", *target_files, "--allow", rel_allow]
            res = subprocess.run(cmd, cwd=ROOT)
            if res.returncode != 0:
                print("check-fast: FAIL check_move", file=sys.stderr)
                failed = True

    # 打印选出的测试和原因
    if test_files:
        print(f"check-fast: 选出 {len(test_files)} 个测试文件：")
        for t in test_files:
            print(f"  {t}")
    else:
        print("check-fast: 没有选出需要跑的测试文件。")

    for r in reasons:
        print(f"check-fast: {r}")

    # 跑选出的测试
    if test_files:
        print("check-fast: 跑测试...")
        if not run_tests(python, test_files):
            print("check-fast: FAIL tests", file=sys.stderr)
            failed = True

    if failed:
        sys.exit(1)

    print("check-fast: 全部通过。")


if __name__ == "__main__":
    main()
