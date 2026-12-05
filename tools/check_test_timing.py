#!/usr/bin/env python3
"""AST 静态检查 tests/ 下 <1s 的真实等待（sleep / timeout），只拦超过基线的增量。

扫描 tests/**/*.py（跳过 __pycache__），检查两类调用参数：
1. 函数名或属性名为 sleep 且非伪时钟接收者（对象/属性名含 clock，如
   clock.sleep、self.clock.sleep）的第一个位置参数；
2. 任意调用中的关键字参数 timeout=...；

当参数为直接数值常量（非布尔）且 0 < val < 1，或为同一模块/作用域简单绑定给
该标识符的数值常量 0 < val < 1 时记为命中；放行 0、>= 1 与伪时钟调用。

基线默认位于 tools/test_timing_baseline.json：实测命中数 <= 基线上限即通过
（避免并行工单清理存量时误拦），超过基线或未登记文件有命中则逐行输出
`文件:行号: ...` 并退出 1。只用标准库。
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASELINE_REL = Path("tools") / "test_timing_baseline.json"
BASE_REFS = ("origin/main", "main")
Number = int | float
ScopeEnv = dict[str, Number | None]


class CheckError(Exception):
    """基线或测试源码无法读取/解析。"""


@dataclass(frozen=True)
class Hit:
    rel_path: str
    lineno: int
    kind: str
    value: Number
    snippet: str


def _is_short_number(value: object) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and 0 < value < 1
    )


def _is_clock_receiver(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return "clock" in node.id.lower()
    if isinstance(node, ast.Attribute):
        return "clock" in node.attr.lower() or _is_clock_receiver(node.value)
    if isinstance(node, ast.Call):
        return _is_clock_receiver(node.func)
    return False


def _mark_store_names(node: ast.AST, env: ScopeEnv) -> None:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store):
            env[sub.id] = None


def _mark_pattern_names(pattern: ast.AST, env: ScopeEnv) -> None:
    for sub in ast.walk(pattern):
        name = getattr(sub, "name", None)
        if isinstance(name, str) and name:
            env[name] = None
        rest = getattr(sub, "rest", None)
        if isinstance(rest, str) and rest:
            env[rest] = None


class _TimingVisitor(ast.NodeVisitor):
    """按词法作用域跟踪简单常量绑定并收集 <1s 等待命中。"""

    def __init__(self, rel_path: str, lines: list[str]) -> None:
        self.rel_path = rel_path
        self.lines = lines
        self.scopes: list[tuple[ScopeEnv, bool]] = []
        self.module_final_env: ScopeEnv = {}
        self.collect_only = False
        self.hits: list[Hit] = []

    def analyze(self, tree: ast.Module) -> list[Hit]:
        mod_env: ScopeEnv = {}
        self.scopes = [(mod_env, False)]
        self.collect_only = True
        self._visit_block(tree.body)
        self.module_final_env = dict(mod_env)

        self.scopes = [({}, False)]
        self.collect_only = False
        self._visit_block(tree.body)
        return self.hits

    def _current_env(self) -> ScopeEnv:
        return self.scopes[-1][0]

    def _resolve_name(self, name: str) -> Number | None:
        in_class_body = bool(self.scopes and self.scopes[-1][1])
        for idx in range(len(self.scopes) - 1, -1, -1):
            env, is_class = self.scopes[idx]
            if is_class and not (in_class_body and idx == len(self.scopes) - 1):
                continue
            if idx == 0 and len(self.scopes) > 1:
                if name in self.module_final_env:
                    return self.module_final_env[name]
                return env.get(name)
            if name in env:
                return env[name]
        return None

    def _eval_num(self, expr: ast.AST) -> Number | None:
        if isinstance(expr, ast.Constant):
            if isinstance(expr.value, (int, float)) and not isinstance(expr.value, bool):
                return expr.value
            return None
        if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.UAdd, ast.USub)):
            inner = self._eval_num(expr.operand)
            if inner is None:
                return None
            return inner if isinstance(expr.op, ast.UAdd) else -inner
        if isinstance(expr, ast.Name):
            return self._resolve_name(expr.id)
        return None

    def _visit_block(self, stmts: list[ast.stmt]) -> None:
        for stmt in stmts:
            self.visit(stmt)

    def _eval_target_values(
        self, target: ast.AST, value: ast.AST | None,
    ) -> list[tuple[str, Number | None]]:
        if isinstance(target, ast.Name):
            return [(target.id, self._eval_num(value) if value is not None else None)]
        if (
            isinstance(target, (ast.Tuple, ast.List))
            and isinstance(value, (ast.Tuple, ast.List))
            and len(target.elts) == len(value.elts)
        ):
            pairs: list[tuple[str, Number | None]] = []
            for sub_target, sub_value in zip(target.elts, value.elts):
                pairs.extend(self._eval_target_values(sub_target, sub_value))
            return pairs
        return [
            (sub.id, None)
            for sub in ast.walk(target)
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Store)
        ]

    def _bind_targets(self, targets: list[ast.expr], value: ast.AST | None) -> None:
        env = self._current_env()
        bindings: list[tuple[str, Number | None]] = []
        for target in targets:
            bindings.extend(self._eval_target_values(target, value))
        for name, resolved in bindings:
            env[name] = resolved

    def _record_hit(self, lineno: int, kind: str, value: Number) -> None:
        snippet = self.lines[lineno - 1].strip() if 1 <= lineno <= len(self.lines) else ""
        self.hits.append(Hit(self.rel_path, lineno, kind, value, snippet))

    def visit_Assign(self, node: ast.Assign) -> None:
        self.visit(node.value)
        self._bind_targets(node.targets, node.value)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if node.value is not None:
            self.visit(node.value)
        self._bind_targets([node.target], node.value)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self.visit(node.value)
        _mark_store_names(node.target, self._current_env())

    def visit_Delete(self, node: ast.Delete) -> None:
        env = self._current_env()
        for target in node.targets:
            if isinstance(target, ast.Name):
                env[target.id] = None

    def visit_Import(self, node: ast.Import) -> None:
        env = self._current_env()
        for alias in node.names:
            env[alias.asname or alias.name.split(".", 1)[0]] = None

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        env = self._current_env()
        for alias in node.names:
            if alias.name != "*":
                env[alias.asname or alias.name] = None

    def visit_NamedExpr(self, node: ast.NamedExpr) -> None:
        self.visit(node.value)
        self._current_env()[node.target.id] = self._eval_num(node.value)

    def visit_If(self, node: ast.If) -> None:
        self.visit(node.test)
        env = self._current_env()
        before = dict(env)
        self._visit_block(node.body)
        body_env = dict(env)
        env.clear()
        env.update(before)
        self._visit_block(node.orelse)
        else_env = dict(env)
        env.clear()
        env.update(before)
        for key in set(body_env) | set(else_env):
            val_b = body_env.get(key)
            val_e = else_env.get(key)
            if val_b == val_e and type(val_b) is type(val_e):
                env[key] = val_b
            elif _is_short_number(val_b):
                env[key] = val_b
            elif _is_short_number(val_e):
                env[key] = val_e
            else:
                env[key] = None

    def visit_For(self, node: ast.For) -> None:
        self.visit(node.iter)
        _mark_store_names(node.target, self._current_env())
        self._visit_block(node.body)
        self._visit_block(node.orelse)

    visit_AsyncFor = visit_For

    def visit_While(self, node: ast.While) -> None:
        self.visit(node.test)
        self._visit_block(node.body)
        self._visit_block(node.orelse)

    def visit_With(self, node: ast.With) -> None:
        env = self._current_env()
        for item in node.items:
            self.visit(item.context_expr)
            if item.optional_vars is not None:
                _mark_store_names(item.optional_vars, env)
        self._visit_block(node.body)

    visit_AsyncWith = visit_With

    def visit_Try(self, node: ast.Try) -> None:
        self._visit_block(node.body)
        env = self._current_env()
        for handler in node.handlers:
            if handler.type is not None:
                self.visit(handler.type)
            if handler.name:
                env[handler.name] = None
            self._visit_block(handler.body)
        self._visit_block(node.orelse)
        self._visit_block(node.finalbody)

    visit_TryStar = visit_Try

    def visit_Match(self, node: ast.Match) -> None:
        self.visit(node.subject)
        env = self._current_env()
        for case in node.cases:
            _mark_pattern_names(case.pattern, env)
            if case.guard is not None:
                self.visit(case.guard)
            self._visit_block(case.body)

    def _visit_arg_defaults(self, args: ast.arguments) -> None:
        for default in args.defaults:
            self.visit(default)
        for kw_default in args.kw_defaults:
            if kw_default is not None:
                self.visit(kw_default)

    @staticmethod
    def _seed_args_env(args: ast.arguments) -> ScopeEnv:
        local_env: ScopeEnv = {}
        for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs):
            local_env[arg.arg] = None
        if args.vararg:
            local_env[args.vararg.arg] = None
        if args.kwarg:
            local_env[args.kwarg.arg] = None
        return local_env

    def _visit_func(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        if self.collect_only:
            return
        for dec in node.decorator_list:
            self.visit(dec)
        self._visit_arg_defaults(node.args)
        self.scopes.append((self._seed_args_env(node.args), False))
        self._visit_block(node.body)
        self.scopes.pop()

    visit_FunctionDef = _visit_func
    visit_AsyncFunctionDef = _visit_func

    def visit_Lambda(self, node: ast.Lambda) -> None:
        if self.collect_only:
            return
        self._visit_arg_defaults(node.args)
        self.scopes.append((self._seed_args_env(node.args), False))
        self.visit(node.body)
        self.scopes.pop()

    def _visit_comp(self, generators: list[ast.comprehension], body_nodes: list[ast.AST]) -> None:
        if generators:
            self.visit(generators[0].iter)
        local_env: ScopeEnv = {}
        self.scopes.append((local_env, False))
        for idx, gen in enumerate(generators):
            if idx > 0:
                self.visit(gen.iter)
            _mark_store_names(gen.target, local_env)
            for cond in gen.ifs:
                self.visit(cond)
        for expr in body_nodes:
            self.visit(expr)
        self.scopes.pop()

    def visit_ListComp(self, node: ast.ListComp) -> None:
        self._visit_comp(node.generators, [node.elt])

    def visit_SetComp(self, node: ast.SetComp) -> None:
        self._visit_comp(node.generators, [node.elt])

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> None:
        self._visit_comp(node.generators, [node.elt])

    def visit_DictComp(self, node: ast.DictComp) -> None:
        self._visit_comp(node.generators, [node.key, node.value])

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if self.collect_only:
            return
        for dec in node.decorator_list:
            self.visit(dec)
        for base in node.bases:
            self.visit(base)
        for kw in node.keywords:
            self.visit(kw.value)
        self.scopes.append(({}, True))
        self._visit_block(node.body)
        self.scopes.pop()

    def visit_Call(self, node: ast.Call) -> None:
        if not self.collect_only:
            func = node.func
            is_sleep = (
                (isinstance(func, ast.Name) and func.id == "sleep")
                or (
                    isinstance(func, ast.Attribute)
                    and func.attr == "sleep"
                    and not _is_clock_receiver(func.value)
                )
            )
            if is_sleep and node.args:
                val = self._eval_num(node.args[0])
                if _is_short_number(val):
                    assert val is not None
                    self._record_hit(node.lineno, f"sleep({val!r})", val)
            for kw in node.keywords:
                if kw.arg == "timeout":
                    val = self._eval_num(kw.value)
                    if _is_short_number(val):
                        assert val is not None
                        self._record_hit(node.lineno, f"timeout={val!r}", val)
        self.generic_visit(node)


def iter_test_files(root: Path) -> list[Path]:
    """返回 tests/ 下全部 .py 文件（跳过 __pycache__），按相对路径排序。"""
    tests_dir = root / "tests"
    if not tests_dir.is_dir():
        return []
    return [
        path
        for path in sorted(tests_dir.rglob("*.py"))
        if path.is_file() and "__pycache__" not in path.parts
    ]


def scan_file(path: Path, rel_path: str) -> list[Hit]:
    """扫描单个测试文件并返回所有命中。"""
    try:
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=rel_path)
    except (OSError, UnicodeDecodeError, SyntaxError) as exc:
        raise CheckError(f"check_test_timing: {rel_path}: {exc}") from exc
    return _TimingVisitor(rel_path, text.splitlines()).analyze(tree)


def scan_tests(root: Path) -> tuple[int, dict[str, list[Hit]]]:
    """扫描 root/tests 下的测试文件，返回 (扫描文件数, {rel_path: [Hit, ...]})。"""
    files = iter_test_files(root)
    hits_by_file: dict[str, list[Hit]] = {}
    for path in files:
        rel_path = path.relative_to(root).as_posix()
        file_hits = scan_file(path, rel_path)
        if file_hits:
            hits_by_file[rel_path] = file_hits
    return len(files), hits_by_file


def parse_baseline(raw_text: str, source: object) -> dict[str, int]:
    """解析基线 JSON 文本为 {rel_path: max_hits}。"""
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise CheckError(f"check_test_timing: 读取基线失败 {source}：{exc}") from exc
    if not isinstance(data, dict):
        raise CheckError(f"check_test_timing: 基线格式必须是 JSON 对象：{source}")
    baseline: dict[str, int] = {}
    for key, val in data.items():
        if not isinstance(key, str) or not key:
            raise CheckError(f"check_test_timing: 基线键必须是非空字符串：{key!r}")
        if not isinstance(val, int) or isinstance(val, bool) or val < 0:
            raise CheckError(f"check_test_timing: {key} 的基线次数必须是非负整数：{val!r}")
        baseline[key] = val
    return baseline


def load_baseline(baseline_path: Path) -> dict[str, int]:
    """读取基线 JSON 为 {rel_path: max_hits}；文件不存在时视为空基线。"""
    if baseline_path.is_dir():
        raise CheckError(f"check_test_timing: 基线路径是目录而非文件：{baseline_path}")
    if not baseline_path.exists():
        return {}
    try:
        raw_text = baseline_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CheckError(f"check_test_timing: 读取基线失败 {baseline_path}：{exc}") from exc
    return parse_baseline(raw_text, baseline_path)


def _git_env() -> dict[str, str]:
    """剥离钩子导出的 GIT_* 变量，确保 git -C 读取目标仓库。"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["LANG"] = "C"
    env["LC_ALL"] = "C"
    return env


def _run_git(root: Path, args: list[str]) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=_git_env(),
        )
    except OSError:
        return None


def _resolve_merge_base(root: Path, ref: str) -> str | None:
    head_res = _run_git(root, ["rev-parse", "--verify", "--quiet", "HEAD^{commit}"])
    ref_res = _run_git(root, ["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"])
    if not head_res or head_res.returncode != 0 or not head_res.stdout.strip():
        return None
    if not ref_res or ref_res.returncode != 0 or not ref_res.stdout.strip():
        return None

    parents_res = _run_git(root, ["rev-list", "--parents", "-n", "1", "HEAD"])
    parents = parents_res.stdout.split()[1:] if parents_res and parents_res.returncode == 0 else []
    subject = "HEAD"
    if len(parents) == 2:
        def _is_ancestor(anc: str, desc: str) -> bool:
            res = _run_git(root, ["merge-base", "--is-ancestor", anc, desc])
            return res is not None and res.returncode == 0

        if _is_ancestor(parents[0], ref) and not _is_ancestor(parents[1], ref) and not _is_ancestor("HEAD", ref):
            subject = parents[1]

    merged = _run_git(root, ["merge-base", subject, ref])
    if merged is None or merged.returncode != 0 or not merged.stdout.strip():
        return None
    return merged.stdout.strip().splitlines()[0]


def _read_baseline_at_commit(root: Path, commit: str, baseline_rel: str, ref: str) -> dict[str, int] | None:
    exists_res = _run_git(root, ["cat-file", "-e", f"{commit}:{baseline_rel}"])
    if exists_res is None or exists_res.returncode != 0:
        return None
    shown = _run_git(root, ["show", f"{commit}:{baseline_rel}"])
    if shown is None or shown.returncode != 0:
        detail = shown.stderr.strip() if shown else "git show 无法启动"
        raise CheckError(f"check_test_timing: 读取基准 {ref}:{baseline_rel} 失败：{detail}")
    return parse_baseline(shown.stdout, f"{ref}:{baseline_rel}")


def read_base_baseline(
    root: Path, baseline_rel: str, explicit_base: str | None = None,
) -> dict[str, int] | None:
    """读取合并基点上的基线字典；仓库无基准分支或基点尚无该文件时返回 None。"""
    if explicit_base is not None:
        commit = _resolve_merge_base(root, explicit_base)
        if commit is None:
            raise CheckError(f"check_test_timing: 无法解析基准 {explicit_base} 的合并基点")
        return _read_baseline_at_commit(root, commit, baseline_rel, explicit_base)

    for ref in BASE_REFS:
        commit = _resolve_merge_base(root, ref)
        if commit is None:
            continue
        return _read_baseline_at_commit(root, commit, baseline_rel, ref)
    return None


def ratchet_problems(base_baseline: dict[str, int], baseline: dict[str, int]) -> list[str]:
    """本分支基线不允许超过合并基点上的基线（只减不增）。"""
    problems: list[str] = []
    for rel_path, count in sorted(baseline.items()):
        base_count = base_baseline.get(rel_path, 0)
        if count > base_count:
            problems.append(
                f"{rel_path}：当前基线 {count}，合并基点上是 {base_count}，基线只能减不能加"
            )
    return problems


def judge(
    hits_by_file: dict[str, list[Hit]], baseline: dict[str, int],
) -> list[tuple[str, int, int, list[Hit]]]:
    """返回超出基线（或未登记且 >= 1）的文件列表：[(rel_path, actual, limit, hits)]。"""
    failing: list[tuple[str, int, int, list[Hit]]] = []
    for rel_path in sorted(hits_by_file):
        file_hits = hits_by_file[rel_path]
        limit = baseline.get(rel_path, 0)
        if len(file_hits) > limit:
            failing.append((rel_path, len(file_hits), limit, file_hits))
    return failing


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="检查 tests/ 下是否新增 <1s 真实等待（sleep / timeout）。")
    parser.add_argument("--root", type=Path, default=None, help="仓库根目录，默认是本工具所在仓库")
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help="基线 JSON 路径，默认是 <root>/tools/test_timing_baseline.json",
    )
    parser.add_argument(
        "--base",
        type=str,
        default=None,
        help="显式指定只减不增棘轮的基准分支或提交（默认优先 origin/main，次选 main）",
    )
    args = parser.parse_args(argv)

    root = (args.root or ROOT).resolve()
    default_baseline_path = (root / DEFAULT_BASELINE_REL).resolve()
    baseline_path = (args.baseline or default_baseline_path).resolve()
    check_ratchet = args.baseline is None or args.base is not None
    try:
        baseline_rel = baseline_path.relative_to(root).as_posix()
    except ValueError:
        baseline_rel = DEFAULT_BASELINE_REL.as_posix()

    try:
        baseline = load_baseline(baseline_path)
        base_baseline = (
            read_base_baseline(root, baseline_rel, args.base)
            if check_ratchet
            else None
        )
        file_count, hits_by_file = scan_tests(root)
    except CheckError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    failing = judge(hits_by_file, baseline)
    ratchet_errs = (
        ratchet_problems(base_baseline, baseline)
        if base_baseline is not None
        else []
    )
    total_hits = sum(len(v) for v in hits_by_file.values())
    baseline_total = sum(baseline.values())

    if failing or ratchet_errs:
        if failing:
            print(
                f"check_test_timing: 发现 {len(failing)} 个文件超出 <1s 真实等待基线：",
                file=sys.stderr,
            )
            for rel_path, actual, limit, file_hits in failing:
                for hit in file_hits:
                    snippet = f" — {hit.snippet}" if hit.snippet else ""
                    print(
                        f"{rel_path}:{hit.lineno}: {hit.kind} <1s 等待"
                        f"（本文件实测 {actual}，基线 {limit}）{snippet}",
                        file=sys.stderr,
                    )
            print(
                "check_test_timing: 请改用 >= 1s、伪时钟 clock.sleep(...) 或按次数驱动桩。",
                file=sys.stderr,
            )
        if ratchet_errs:
            print(
                f"check_test_timing: 基线只减不增棘轮未通过（共 {len(ratchet_errs)} 项）：",
                file=sys.stderr,
            )
            for err in ratchet_errs:
                print(f"  {err}", file=sys.stderr)
        return 1

    print(
        f"check_test_timing: 扫描 {file_count} 个测试文件，命中 {total_hits} 处"
        f"（基线上限 {baseline_total}），通过"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
