#!/usr/bin/env python3
"""Run Python unittest files/modules across parallel worker processes.

Standard-library only. Supports `discover` options, explicit module/file
targets, `LEAD_GROUP_SKIP=1` filtering during directory discovery, per-shard
`PY_RESULTS_FILE` recording with read-merge-atomic-replace, and bounded
concurrency via `PY_SHARDS_JOBS` / `--jobs`.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import fnmatch
import json
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Mapping

DEFAULT_MAX_JOBS = 4
ENV_JOBS = "PY_SHARDS_JOBS"
ENV_RESULTS = "PY_RESULTS_FILE"
ENV_LEAD_SKIP = "LEAD_GROUP_SKIP"
ENV_TEST_HOME = "ORCBOARD_TEST_HOME"
ENV_STATE = "ORCBOARD_STATE"
ENV_FAKE_BIN_LOG = "ORCBOARD_FAKE_BIN_LOG"
PER_FILE_BASE_WEIGHT = 256

_UNSET = object()

_SITECUSTOMIZE_SOURCE = """\
import os
import sys

OUT = os.environ.get("PY_RESULTS_FILE")
if OUT and list(getattr(sys, "orig_argv", [])[1:3]) == ["-m", "unittest"]:
    del os.environ["PY_RESULTS_FILE"]
    import json
    import unittest

    class RecordingResult(unittest.TextTestResult):
        statuses = {}

        def startTest(self, test):
            self.statuses.setdefault(test.id(), "passed")
            super().startTest(test)

        def _mark(self, test, status):
            if self.statuses.get(test.id(), "passed") == "passed":
                self.statuses[test.id()] = status

        def addFailure(self, test, err):
            self._mark(test, "failed")
            super().addFailure(test, err)

        def addError(self, test, err):
            self._mark(test, "error")
            super().addError(test, err)

        def addSkip(self, test, reason):
            self._mark(test, "skipped")
            super().addSkip(test, reason)

        def addExpectedFailure(self, test, err):
            self._mark(test, "expected_failure")
            super().addExpectedFailure(test, err)

        def addUnexpectedSuccess(self, test):
            self._mark(test, "unexpected_success")
            super().addUnexpectedSuccess(test)

        def addSubTest(self, test, subtest, err):
            if err is not None:
                self._mark(test, "failed" if issubclass(err[0], test.failureException) else "error")
            super().addSubTest(test, subtest, err)

    _plain_run = unittest.TextTestRunner.run

    def _recording_run(self, test):
        RecordingResult.statuses = {}
        try:
            return _plain_run(self, test)
        finally:
            abs_out = os.path.abspath(OUT)
            merged = {}
            try:
                with open(abs_out, encoding="utf-8") as fh:
                    for entry in json.load(fh)["tests"]:
                        merged[entry["id"]] = entry["status"]
            except (OSError, ValueError, KeyError, TypeError):
                pass
            merged.update(RecordingResult.statuses)
            os.makedirs(os.path.dirname(abs_out), exist_ok=True)
            tmp = abs_out + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(
                    {"tests": [{"id": k, "status": v} for k, v in sorted(merged.items())]},
                    fh,
                    ensure_ascii=False,
                    indent=1,
                )
            os.replace(tmp, abs_out)

    unittest.TextTestRunner.resultclass = RecordingResult
    unittest.TextTestRunner.run = _recording_run
"""


def resolve_jobs(
    cli_jobs: int | None,
    *,
    env: Mapping[str, str] | None = None,
    cpu_count: object = _UNSET,
) -> int:
    """Resolve worker process concurrency from CLI flag, PY_SHARDS_JOBS, or CPU cap."""
    if cli_jobs is not None:
        if cli_jobs < 1:
            raise ValueError(f"run_py_shards: --jobs must be >= 1, got {cli_jobs}")
        return cli_jobs

    source_env = os.environ if env is None else env
    raw = source_env.get(ENV_JOBS, "").strip()
    if raw:
        try:
            parsed = int(raw)
        except ValueError as exc:
            raise ValueError(f"run_py_shards: invalid {ENV_JOBS}={raw!r}") from exc
        if parsed < 1:
            raise ValueError(f"run_py_shards: {ENV_JOBS} must be >= 1, got {parsed}")
        return parsed

    detected = os.cpu_count() if cpu_count is _UNSET else cpu_count
    return max(1, min(detected or 1, DEFAULT_MAX_JOBS))


def infer_top_dir(start_dir: Path) -> Path:
    """Mirror unittest discovery's top-level directory inference when -t is omitted."""
    cur = start_dir.resolve()
    if not (cur / "__init__.py").is_file():
        return cur
    while (cur / "__init__.py").is_file() and cur.parent != cur:
        cur = cur.parent
    return cur


def _is_package_chain(rel_parts: tuple[str, ...], top_abs: Path) -> bool:
    cur = top_abs
    for part in rel_parts:
        if not part.isidentifier():
            return False
        cur = cur / part
        if not (cur / "__init__.py").is_file():
            return False
    return True


def to_unittest_target(file_path: Path, top_dir: Path) -> str:
    """Convert a test file path to a dotted unittest module name when importable under top_dir."""
    file_abs = file_path.resolve()
    top_abs = top_dir.resolve()
    try:
        rel = file_abs.relative_to(top_abs)
    except ValueError:
        return str(file_abs)
    if rel.stem.isidentifier() and _is_package_chain(rel.parts[:-1], top_abs):
        if len(rel.parts) == 1:
            return rel.stem
        return ".".join((*rel.parts[:-1], rel.stem))
    return str(file_abs)


def discover_targets(
    start_dir: Path,
    top_dir: Path,
    pattern: str = "test*.py",
    *,
    lead_group_skip: bool = False,
) -> list[tuple[str, Path | None]]:
    """Collect test files under start_dir, excluding tests/lead when lead_group_skip is active."""
    if not start_dir.is_dir():
        raise ValueError(f"run_py_shards: start directory is not a directory: {start_dir}")

    start_abs = start_dir.resolve()
    top_abs = top_dir.resolve()
    lead_dir = (top_abs / "tests" / "lead").resolve()
    found: list[Path] = []

    def _walk(directory: Path) -> None:
        resolved = directory.resolve()
        if lead_group_skip and (resolved == lead_dir or resolved.is_relative_to(lead_dir)):
            return
        entries = sorted(directory.iterdir(), key=lambda p: p.name)
        subdirs: list[Path] = []
        for entry in entries:
            if entry.is_dir():
                if not entry.name.startswith(".") and entry.name != "__pycache__":
                    if (entry / "__init__.py").is_file() and entry.name.isidentifier():
                        subdirs.append(entry)
                continue
            if not entry.is_file() or entry.name == "__init__.py":
                continue
            if entry.suffix == ".py" and fnmatch.fnmatch(entry.name, pattern):
                found.append(entry)
        for sub in subdirs:
            _walk(sub)

    _walk(start_abs)
    return [(to_unittest_target(path, top_abs), path) for path in found]


def _weight_path_for_dotted(target: str, top_abs: Path) -> Path | None:
    parts = target.split(".")
    for end in range(len(parts), 0, -1):
        candidate = top_abs.joinpath(*parts[:end]).with_suffix(".py")
        if candidate.is_file():
            return candidate
    return None


def resolve_targets(
    raw_targets: list[str],
    *,
    discover_mode: bool,
    start_dir: str | None,
    top_dir: str | None,
    pattern: str,
    lead_group_skip: bool,
    cwd: Path,
) -> tuple[list[tuple[str, Path | None]], Path]:
    """Resolve CLI targets into deduplicated (unittest_target, weight_path) pairs and top_dir."""
    if discover_mode:
        start_path = (cwd / (start_dir or ".")).resolve()
        top_path = (cwd / top_dir).resolve() if top_dir else infer_top_dir(start_path)
        return discover_targets(start_path, top_path, pattern, lead_group_skip=lead_group_skip), top_path

    top_path = (cwd / top_dir).resolve() if top_dir else cwd.resolve()
    collected: list[tuple[str, Path | None]] = []
    for raw in raw_targets:
        candidate = cwd / raw
        if candidate.is_dir():
            collected.extend(
                discover_targets(candidate, top_path, pattern, lead_group_skip=lead_group_skip)
            )
            continue
        is_path_like = candidate.is_file() or raw.endswith(".py") or "/" in raw or os.sep in raw
        if is_path_like:
            if candidate.is_file():
                resolved = candidate.resolve()
                collected.append((to_unittest_target(resolved, top_path), resolved))
            else:
                collected.append((raw, None))
            continue
        collected.append((raw, _weight_path_for_dotted(raw, top_path)))

    seen: set[str] = set()
    unique: list[tuple[str, Path | None]] = []
    for target, weight_path in collected:
        if target in seen:
            continue
        seen.add(target)
        unique.append((target, weight_path))
    return unique, top_path


def _target_weight(path: Path | None) -> int:
    if path is None:
        return PER_FILE_BASE_WEIGHT
    try:
        return max(path.stat().st_size, 0) + PER_FILE_BASE_WEIGHT
    except OSError:
        return PER_FILE_BASE_WEIGHT


def partition_shards(targets: list[tuple[str, Path | None]], jobs: int) -> list[list[str]]:
    """Partition targets into min(jobs, len(targets)) balanced shards using LPT."""
    if not targets:
        return []
    shard_count = min(jobs, len(targets))
    weighted = [
        (idx, name, _target_weight(path))
        for idx, (name, path) in enumerate(targets)
    ]
    weighted.sort(key=lambda item: (-item[2], item[0]))

    buckets: list[list[tuple[int, str]]] = [[] for _ in range(shard_count)]
    loads = [0] * shard_count
    for idx, name, weight in weighted:
        target_idx = min(range(shard_count), key=lambda i: (loads[i], len(buckets[i]), i))
        buckets[target_idx].append((idx, name))
        loads[target_idx] += weight

    shards: list[list[str]] = []
    for bucket in buckets:
        if not bucket:
            continue
        bucket.sort(key=lambda item: item[0])
        shards.append([name for _, name in bucket])
    return shards


def build_worker_env(
    base_env: Mapping[str, str],
    shard_idx: int,
    tmp_root: Path,
    *,
    hook_dir: Path | None,
    shard_results_path: Path | None,
) -> dict[str, str]:
    """Build an isolated environment dictionary for a single shard subprocess."""
    env = dict(base_env)
    env.pop(ENV_FAKE_BIN_LOG, None)

    if env.get(ENV_TEST_HOME, "").strip():
        shard_home = tmp_root / f"shard-{shard_idx}" / "home"
        shard_home.mkdir(parents=True, exist_ok=True)
        env["HOME"] = str(shard_home)
        env[ENV_TEST_HOME] = str(shard_home)
        env[ENV_STATE] = str(shard_home / ".local" / "state" / "orcboard" / "state.json")

    path_entries: list[str] = []
    if hook_dir is not None:
        path_entries.append(str(hook_dir))
    existing = env.get("PYTHONPATH", "")
    if existing:
        path_entries.extend(part for part in existing.split(os.pathsep) if part)
    if path_entries:
        env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys(path_entries))
    else:
        env.pop("PYTHONPATH", None)

    if shard_results_path is not None:
        env[ENV_RESULTS] = str(shard_results_path)
    else:
        env.pop(ENV_RESULTS, None)

    return env


def _load_results_entries(path: Path) -> dict[str, str]:
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        return {}
    payload = json.loads(text)
    if not isinstance(payload, dict) or not isinstance(payload.get("tests"), list):
        raise ValueError(f"invalid results schema in {path}")
    entries: dict[str, str] = {}
    for item in payload["tests"]:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not isinstance(item.get("status"), str):
            raise ValueError(f"invalid test entry in {path}: {item!r}")
        entries[item["id"]] = item["status"]
    return entries


def merge_and_write_results(target_path: Path, shard_files: list[tuple[int, Path]]) -> list[str]:
    """Validate shard result files, merge with existing target entries, and atomically replace target."""
    missing_errors: list[str] = []
    parsed_shards: list[dict[str, str]] = []
    for idx, shard_file in shard_files:
        if not shard_file.is_file():
            missing_errors.append(f"shard {idx} did not produce {ENV_RESULTS} ({shard_file})")
            continue
        try:
            text = shard_file.read_text(encoding="utf-8")
            if not text.strip():
                missing_errors.append(f"shard {idx} wrote an empty {ENV_RESULTS} ({shard_file})")
                continue
            parsed_shards.append(_load_results_entries(shard_file))
        except (OSError, ValueError, KeyError, TypeError) as exc:
            missing_errors.append(f"shard {idx} failed to read {ENV_RESULTS} ({shard_file}): {exc}")

    if missing_errors:
        return missing_errors

    merged: dict[str, str] = {}
    if target_path.exists():
        merged.update(_load_results_entries(target_path))
    for entries in parsed_shards:
        merged.update(entries)

    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target_path.name}.", suffix=".tmp", dir=str(target_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(
                {"tests": [{"id": k, "status": v} for k, v in sorted(merged.items())]},
                fh,
                ensure_ascii=False,
                indent=1,
            )
        os.replace(tmp_name, target_path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return []


def _parse_args(argv: list[str]) -> tuple[argparse.Namespace, bool, list[str], list[str]]:
    parser = argparse.ArgumentParser(description="Run unittest targets in parallel shards.")
    parser.add_argument("-j", "--jobs", type=int, default=None, help="Maximum concurrent worker processes.")
    parser.add_argument("--python", default=None, help="Python executable for worker processes.")
    parser.add_argument("-s", "--start-directory", default=None, help="Directory to start discovery.")
    parser.add_argument("-t", "--top-level-directory", default=None, help="Top-level directory of project.")
    parser.add_argument("-p", "--pattern", default="test*.py", help="Pattern to match test files.")
    parser.add_argument("-q", "--quiet", action="store_true", help="Quiet unittest output.")
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose unittest output.")
    parser.add_argument("-f", "--failfast", action="store_true", help="Stop on first fail or error.")
    parser.add_argument("-b", "--buffer", action="store_true", help="Buffer stdout and stderr during tests.")
    parser.add_argument("-c", "--catch", action="store_true", help="Catch Ctrl-C and display results.")
    parser.add_argument("--locals", action="store_true", help="Show local variables in tracebacks.")
    parser.add_argument("-k", action="append", default=[], help="Only run tests matching pattern.")
    parser.add_argument("targets", nargs="*", help="Test modules, files, directories, or 'discover'.")

    args = parser.parse_args(argv)
    targets = list(args.targets)
    discover_mode = False
    if targets and targets[0] == "discover":
        discover_mode = True
        targets = targets[1:]
        if targets:
            parser.error(f"unrecognized arguments after discover: {' '.join(targets)}")
    elif args.start_directory is not None:
        discover_mode = True

    unittest_flags: list[str] = []
    if args.quiet:
        unittest_flags.append("-q")
    if args.verbose:
        unittest_flags.append("-v")
    if args.failfast:
        unittest_flags.append("-f")
    if args.buffer:
        unittest_flags.append("-b")
    if args.catch:
        unittest_flags.append("-c")
    if args.locals:
        unittest_flags.append("--locals")
    for pat in args.k:
        unittest_flags.extend(["-k", pat])

    return args, discover_mode, targets, unittest_flags


def main(argv: list[str] | None = None) -> int:
    raw_argv = sys.argv[1:] if argv is None else argv
    args, discover_mode, raw_targets, unittest_flags = _parse_args(raw_argv)

    try:
        jobs = resolve_jobs(args.jobs)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if not discover_mode and not raw_targets:
        print("run_py_shards: 没有可运行的测试目标，跳过。")
        return 0

    cwd = Path.cwd()
    lead_group_skip = os.environ.get(ENV_LEAD_SKIP) == "1"
    try:
        targets, top_dir = resolve_targets(
            raw_targets,
            discover_mode=discover_mode,
            start_dir=args.start_directory,
            top_dir=args.top_level_directory,
            pattern=args.pattern,
            lead_group_skip=lead_group_skip,
            cwd=cwd,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if not targets:
        print("run_py_shards: 没有可运行的测试文件，跳过。")
        return 0

    shards = partition_shards(targets, jobs)
    python_exe = args.python or sys.executable
    results_env = os.environ.get(ENV_RESULTS, "").strip()
    target_results_path = Path(os.path.abspath(results_env)) if results_env else None

    with tempfile.TemporaryDirectory(prefix="orcboard-py-shards-") as tmp_str:
        tmp_root = Path(tmp_str)
        hook_dir: Path | None = None
        if target_results_path is not None:
            hook_dir = tmp_root / "py-hook"
            hook_dir.mkdir(parents=True, exist_ok=True)
            (hook_dir / "sitecustomize.py").write_text(_SITECUSTOMIZE_SOURCE, encoding="utf-8")

        shard_results: list[tuple[int, Path]] = []
        active_procs: set[subprocess.Popen[str]] = set()
        proc_lock = threading.Lock()
        io_lock = threading.Lock()

        worker_cwd = cwd if top_dir == cwd.resolve() else top_dir

        def _run_shard(idx: int, shard_targets: list[str], shard_results_path: Path | None) -> tuple[int, int]:
            worker_env = build_worker_env(
                os.environ,
                idx,
                tmp_root,
                hook_dir=hook_dir,
                shard_results_path=shard_results_path,
            )
            cmd = [python_exe, "-m", "unittest", *unittest_flags, *shard_targets]
            proc = subprocess.Popen(
                cmd,
                cwd=str(worker_cwd),
                env=worker_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            with proc_lock:
                active_procs.add(proc)
            try:
                out, err = proc.communicate()
            finally:
                with proc_lock:
                    active_procs.discard(proc)

            with io_lock:
                if out:
                    sys.stdout.write(out)
                    sys.stdout.flush()
                if err:
                    sys.stderr.write(err)
                    sys.stderr.flush()
                if proc.returncode != 0:
                    sys.stderr.write(
                        f"run_py_shards: shard {idx + 1}/{len(shards)} failed (exit {proc.returncode}): "
                        f"{' '.join(shard_targets)}\n"
                    )
                    sys.stderr.flush()
            return idx, proc.returncode

        exit_codes: dict[int, int] = {}
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(shards)) as pool:
                futures = []
                for idx, shard_targets in enumerate(shards):
                    shard_file = (tmp_root / f"shard-{idx}-results.json") if target_results_path is not None else None
                    if shard_file is not None:
                        shard_results.append((idx, shard_file))
                    futures.append(pool.submit(_run_shard, idx, shard_targets, shard_file))
                for future in concurrent.futures.as_completed(futures):
                    idx, code = future.result()
                    exit_codes[idx] = code
        except KeyboardInterrupt:
            with proc_lock:
                procs = list(active_procs)
            for proc in procs:
                try:
                    proc.kill()
                except OSError:
                    pass
            return 130

        first_failure = next((exit_codes[i] for i in range(len(shards)) if exit_codes.get(i, 0) != 0), 0)

        if target_results_path is not None:
            try:
                merge_errors = merge_and_write_results(target_results_path, shard_results)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                print(f"run_py_shards: failed to update {ENV_RESULTS} ({target_results_path}): {exc}", file=sys.stderr)
                return first_failure or 1
            if merge_errors:
                for msg in merge_errors:
                    print(f"run_py_shards: {msg}", file=sys.stderr)
                return first_failure or 1

        return first_failure


if __name__ == "__main__":
    sys.exit(main())
