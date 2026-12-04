#!/usr/bin/env python3
"""提交前和推送前用 gitleaks 拦密钥（#1、#2）。

用法（在检出根下跑）：
  python3 -I tools/secret_gate.py                      扫暂存区里将要提交的内容（提交前钩子）
  python3 -I tools/secret_gate.py message <说明文件>   扫提交说明（提交说明钩子）
  python3 -I tools/secret_gate.py push <推送地址>      扫将要推往网络地址的提交、说明和引用名（推送钩子），标准输入是 git 给的引用行

退出码：
  0  通过（或本地去处、仅删除引用、无待扫内容）
  1  有命中（仅输出规则名、文件、行号，绝不输出命中值）
  2  找不到固定版本的 gitleaks、配置缺失、存在 .gitleaksignore、带传输前缀或认不出的推送地址、非提交引用、工具或 git 出错、参数错误（出错不放行）
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys

sys.dont_write_bytecode = True

VERSION = "8.30.1"
ENV_GITLEAKS = "ORCBOARD_GITLEAKS"
INSTALL_HINT = "python3 tools/get_gitleaks.py"
IGNORE_FILENAME = ".gitleaksignore"
# 真 gitleaks 8.30.1 自己出错时退出 1（读不到设置）或 126（不认识的参数），这里用专用码区分「有命中」和工具出错。
LEAKS_EXIT_CODE = 10
LS_REMOTE_TIMEOUT = 120
GITLEAKS_TIMEOUT = 300
PUSH_BATCH_SIZE = 200

SCRIPT_ROOT = Path(__file__).resolve().parent.parent
PUSH_ROW = re.compile(r"\S+ (?P<new>[0-9a-f]{40}|[0-9a-f]{64}) (?P<ref>\S+) (?:[0-9a-f]{40}|[0-9a-f]{64})")
SHA_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")


def default_cache_binary() -> Path:
    """返回固定版本 gitleaks 的默认缓存路径。"""
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    cache_root = Path(os.path.expanduser(xdg)) if xdg else (Path.home() / ".cache")
    return cache_root / "orcboard" / "gitleaks" / VERSION / "gitleaks"


def is_pinned_version(binary: Path) -> bool:
    """校验默认缓存目录里的 gitleaks 版本与固定版本一致。"""
    try:
        res = subprocess.run(
            [str(binary), "version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if res.returncode != 0:
        return False
    return bool(re.search(rf"(?<!\d){re.escape(VERSION)}(?!\d)", res.stdout))


def resolve_gitleaks() -> Path | None:
    """只从 ORCBOARD_GITLEAKS 或固定缓存路径找 gitleaks，不走 PATH。"""
    override = os.environ.get(ENV_GITLEAKS, "").strip()
    if override:
        path = Path(os.path.expanduser(override))
        if path.is_file() and os.access(path, os.X_OK):
            return path
        return None
    cache_bin = default_cache_binary()
    if cache_bin.is_file() and os.access(cache_bin, os.X_OK) and is_pinned_version(cache_bin):
        return cache_bin
    return None


def resolve_config(repo_root: Path) -> Path | None:
    """优先使用检出根目录的 .gitleaks.toml，找不到时回退到工具所在仓库的 .gitleaks.toml。"""
    for candidate in (repo_root / ".gitleaks.toml", SCRIPT_ROOT / ".gitleaks.toml"):
        if candidate.is_file():
            return candidate
    return None


def run_git(
    repo_root: Path,
    *args: str,
    stdin: str | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """在检出根下执行 git；保留 GIT_DIR / GIT_INDEX_FILE 等钩子环境变量。"""
    return subprocess.run(
        ["git", *args],
        cwd=repo_root,
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def load_privacy_gate():
    """加载同目录下的 privacy_gate.py，两道闸共用同一个推送地址判断。"""
    path = Path(__file__).resolve().parent / "privacy_gate.py"
    spec = importlib.util.spec_from_file_location("privacy_gate", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 {path.name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_gh_guard():
    """加载领队技能的 gh_guard.py，扫文字统一调它的 run_gitleaks_stdin。"""
    path = SCRIPT_ROOT / "skills" / "lead" / "scripts" / "gh_guard.py"
    spec = importlib.util.spec_from_file_location("gh_guard", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 {path.name}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def stderr_has_error(stderr: str) -> bool:
    """gitleaks 遇 git 报错时可能仅打 ERR/FTL 日志而退出 0；有 ERR/FTL 即判工具出错。"""
    for line in stderr.splitlines():
        tokens = line.split()
        if tokens and tokens[0] in ("ERR", "FTL"):
            return True
        if len(tokens) >= 2 and tokens[1] in ("ERR", "FTL"):
            return True
    return False


def refuse_if_ignore_file(work_dir: Path, prefix: str) -> bool:
    """检查 work_dir 根下是否有 .gitleaksignore（含悬空符号链接）；有则拒绝扫描。"""
    ignore_path = work_dir / IGNORE_FILENAME
    try:
        os.lstat(ignore_path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        print(f"{prefix}: 无法检查 {IGNORE_FILENAME}（{exc}），不放行", file=sys.stderr)
        return True
    print(
        f"{prefix}: 检测到扫描目录根下存在 {IGNORE_FILENAME}，不放行；"
        "误报放行请另开工单修改 .gitleaks.toml，不在当前提交自行添加",
        file=sys.stderr,
    )
    return True


def execute_gitleaks(
    binary: Path,
    work_dir: Path,
    config: Path,
    mode_args: list[str],
    *,
    prefix: str = "secret_gate",
) -> tuple[int, list[dict[str, object]]]:
    """在 work_dir 下执行 gitleaks 扫描，返回 (状态码 0/1/2, 命中列表)。不转发原始命中值。"""
    if refuse_if_ignore_file(work_dir, prefix):
        return 2, []
    argv = [
        str(binary),
        *mode_args,
        "--no-banner",
        "--no-color",
        "--redact",
        "--ignore-gitleaks-allow",
        "--exit-code",
        str(LEAKS_EXIT_CODE),
        "-c",
        str(config),
        "-f",
        "json",
        "-r",
        "-",
    ]
    try:
        res = subprocess.run(
            argv,
            cwd=work_dir,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=GITLEAKS_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        print(f"{prefix}: gitleaks 运行超时，不放行", file=sys.stderr)
        return 2, []
    except OSError as exc:
        print(f"{prefix}: 无法启动 gitleaks（{exc}），不放行", file=sys.stderr)
        return 2, []

    if res.returncode == LEAKS_EXIT_CODE:
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError:
            print(f"{prefix}: gitleaks 输出无法解析，不放行", file=sys.stderr)
            return 2, []
        if not isinstance(data, list) or not data:
            print(f"{prefix}: gitleaks 命中报告为空或格式异常，不放行", file=sys.stderr)
            return 2, []
        findings = [item for item in data if isinstance(item, dict)]
        if len(findings) != len(data):
            print(f"{prefix}: gitleaks 命中条目格式异常，不放行", file=sys.stderr)
            return 2, []
        return 1, findings

    if res.returncode == 0:
        if stderr_has_error(res.stderr):
            print(f"{prefix}: gitleaks 日志报 ERR/FTL，不放行", file=sys.stderr)
            return 2, []
        try:
            data = json.loads(res.stdout)
        except json.JSONDecodeError:
            print(f"{prefix}: gitleaks 输出不是有效 JSON，不放行", file=sys.stderr)
            return 2, []
        if data not in ([], None):
            print(f"{prefix}: gitleaks 返回 0 但报告非空，不放行", file=sys.stderr)
            return 2, []
        return 0, []

    print(f"{prefix}: gitleaks 运行失败（退出码 {res.returncode}），不放行", file=sys.stderr)
    return 2, []


def run_gitleaks(
    binary: Path,
    repo_root: Path,
    config: Path,
    git_args: list[str],
) -> tuple[int, list[dict[str, object]]]:
    """调用 gitleaks git 扫描，返回 (状态码 0/1/2, 命中列表)。不转发原始命中值。"""
    return execute_gitleaks(binary, repo_root, config, ["git", *git_args], prefix="secret_gate")


def path_in_target(repo_root: Path, commit: str, path: str) -> bool:
    """判断路径是否存在于指定提交（commit 非空）或暂存区（commit 为空）中。"""
    spec = f"{commit}:{path}" if commit else f":{path}"
    res = run_git(repo_root, "cat-file", "-t", "--", spec)
    return res.returncode == 0 and res.stdout.strip() == "blob"


def plain_finding_path(repo_root: Path, commit: str, file_path: str) -> str:
    """去掉 diff 解析留下的 a/、b/ 前缀；先核对原路径是否真在提交或暂存区里，避免误削真实目录名。"""
    if not file_path.startswith(("a/", "b/")) or len(file_path) <= 2:
        return file_path
    if path_in_target(repo_root, commit, file_path):
        return file_path
    stripped = file_path[2:]
    if path_in_target(repo_root, commit, stripped):
        return stripped
    return file_path


def report_findings(repo_root: Path, findings: list[dict[str, object]]) -> None:
    """只打印规则名、文件路径、行号（及提交短 sha），绝不打印命中内容。"""
    print("secret_gate: 发现疑似密钥，已拦截（规则名 文件 行号）：", file=sys.stderr)
    for item in findings:
        rule = str(item.get("RuleID") or "unknown")
        raw_path = str(item.get("File") or "<unknown>")
        line = item.get("StartLine")
        commit = str(item.get("Commit") or "").strip()
        file_path = plain_finding_path(repo_root, commit, raw_path)
        loc = f"{file_path}:{line}" if line is not None else file_path
        suffix = f" ({commit[:12]})" if commit else ""
        print(f"  {rule}: {loc}{suffix}", file=sys.stderr)


def require_gitleaks_and_config(repo_root: Path) -> tuple[Path, Path] | None:
    binary = resolve_gitleaks()
    if binary is None:
        print(f"secret_gate: 未找到固定版本 gitleaks（{VERSION}），请先运行：{INSTALL_HINT}", file=sys.stderr)
        return None
    config = resolve_config(repo_root)
    if config is None:
        print("secret_gate: 找不到 .gitleaks.toml，不放行", file=sys.stderr)
        return None
    return binary, config


def scan_staged(repo_root: Path) -> int:
    resolved = require_gitleaks_and_config(repo_root)
    if resolved is None:
        return 2
    binary, config = resolved
    code, findings = run_gitleaks(binary, repo_root, config, ["--pre-commit", "--staged"])
    if code == 1:
        report_findings(repo_root, findings)
    return code


def scan_texts(
    binary: Path,
    config: Path,
    segments: list[tuple[str, str]],
    *,
    prefix: str = "secret_gate",
) -> tuple[int, list[dict[str, object]]]:
    """用 gh_guard.run_gitleaks_stdin 扫一组 (位置说明, 文字)，按上限分批，返回 (0/1/2, 命中)。"""
    try:
        guard = load_gh_guard()
        run_stdin = guard.run_gitleaks_stdin
        limit = guard.GITLEAKS_TEXT_LIMIT
    except Exception:
        print(f"{prefix}: 无法加载密钥文本扫描模块，不放行", file=sys.stderr)
        return 2, []
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        print(f"{prefix}: 密钥文本扫描长度上限无效，不放行", file=sys.stderr)
        return 2, []

    try:
        rules = config.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        print(f"{prefix}: 无法读取 .gitleaks.toml，不放行", file=sys.stderr)
        return 2, []

    batches: list[tuple[bytes, list[tuple[str, int] | None]]] = []
    cur_lines: list[str] = []
    cur_map: list[tuple[str, int] | None] = []
    cur_bytes = 0

    for where, text in segments:
        if not text.strip():
            continue
        lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        if lines and lines[-1] == "":
            lines.pop()
        if not lines:
            continue
        seg_payload = ("\n".join(lines) + "\n").encode("utf-8", "replace")
        seg_len = len(seg_payload)
        if seg_len > limit:
            print(f"{prefix}: 单段文字超过 {limit} 字节上限，无法扫描，不放行", file=sys.stderr)
            return 2, []
        # 段间插一行 "." 分隔，防止不同段拼接后跨边界触发多行规则。
        sep_len = 2 if cur_lines else 0
        if cur_lines and cur_bytes + sep_len + seg_len > limit:
            batches.append((("\n".join(cur_lines) + "\n").encode("utf-8", "replace"), cur_map))
            cur_lines = []
            cur_map = []
            cur_bytes = 0
            sep_len = 0
        if cur_lines:
            cur_lines.append(".")
            cur_map.append(None)
        cur_lines.extend(lines)
        cur_map.extend((where, line_no) for line_no in range(1, len(lines) + 1))
        cur_bytes += sep_len + seg_len

    if cur_lines:
        batches.append((("\n".join(cur_lines) + "\n").encode("utf-8", "replace"), cur_map))

    if not batches:
        return 0, []

    findings: list[dict[str, object]] = []
    for payload, line_map in batches:
        try:
            raw = run_stdin(binary, payload, rules)
        except Exception:
            print(f"{prefix}: 密钥文本扫描失败，不放行", file=sys.stderr)
            return 2, []
        if not isinstance(raw, list):
            print(f"{prefix}: 密钥文本扫描返回格式异常，不放行", file=sys.stderr)
            return 2, []
        for item in raw:
            if not isinstance(item, dict):
                print(f"{prefix}: 密钥文本扫描命中格式异常，不放行", file=sys.stderr)
                return 2, []
            rule = str(item.get("RuleID") or "unknown")
            start_line = item.get("StartLine")
            if isinstance(start_line, int) and not isinstance(start_line, bool) and 1 <= start_line <= len(line_map):
                mapped = line_map[start_line - 1]
                if mapped is not None:
                    where, local_line = mapped
                else:
                    where, local_line = "文本", 1
            else:
                valid = isinstance(start_line, int) and not isinstance(start_line, bool) and start_line > 0
                where, local_line = "文本", start_line if valid else 1
            findings.append({"RuleID": rule, "File": where, "StartLine": local_line})

    if findings:
        return 1, findings
    return 0, []


def commit_message_segments(
    repo_root: Path,
    commits: list[str],
    *,
    prefix: str = "secret_gate",
) -> list[tuple[str, str]] | None:
    """读取一组提交的说明，返回 [(f'提交 {sha[:12]} 的说明', message), ...]；出错返回 None。"""
    unique = list(dict.fromkeys(commits))
    if not unique:
        return []
    try:
        res = run_git(
            repo_root,
            "--no-replace-objects",
            "-c",
            "log.showSignature=false",
            "log",
            "--no-walk=unsorted",
            "--stdin",
            "--encoding=UTF-8",
            "-z",
            "--format=%H%n%B",
            stdin="".join(f"{sha}\n" for sha in unique),
            timeout=GITLEAKS_TIMEOUT,
        )
    except (OSError, subprocess.TimeoutExpired):
        print(f"{prefix}: 读取提交说明失败（git log 失败），不放行", file=sys.stderr)
        return None
    if res.returncode != 0:
        print(f"{prefix}: 读取提交说明失败（git log 失败），不放行", file=sys.stderr)
        return None
    segments: list[tuple[str, str]] = []
    for record in res.stdout.split("\0"):
        if not record:
            continue
        sha, sep, message = record.partition("\n")
        if not sep or not SHA_RE.fullmatch(sha):
            print(f"{prefix}: git log 输出格式异常，不放行", file=sys.stderr)
            return None
        segments.append((f"提交 {sha[:12]} 的说明", message))
    return segments


def scan_message(repo_root: Path, msg_path: Path) -> int:
    resolved = require_gitleaks_and_config(repo_root)
    if resolved is None:
        return 2
    binary, config = resolved
    try:
        text = load_privacy_gate().message_text(msg_path)
    except Exception:
        print("secret_gate: 无法读取提交说明，不放行", file=sys.stderr)
        return 2
    code, findings = scan_texts(binary, config, [("提交说明", text)], prefix="secret_gate")
    if code == 1:
        report_findings(repo_root, findings)
    return code


def scan_commit_messages(
    repo_root: Path,
    binary: Path,
    config: Path,
    commits: list[str],
    *,
    prefix: str = "secret_gate",
) -> int:
    """读取一组提交的说明并扫密钥，命中时打印报告，返回 0/1/2。"""
    segments = commit_message_segments(repo_root, commits, prefix=prefix)
    if segments is None:
        return 2
    code, findings = scan_texts(binary, config, segments, prefix=prefix)
    if code == 1:
        report_findings(repo_root, findings)
    return code


def destination_commits(repo_root: Path, dest: str) -> list[str] | None:
    """目的地现在的引用指向、且本地存在的提交；读不到返回 None。"""
    try:
        listed = run_git(repo_root, "ls-remote", "--", dest, timeout=LS_REMOTE_TIMEOUT)
    except subprocess.TimeoutExpired:
        return None
    if listed.returncode != 0:
        return None
    shas = []
    seen = set()
    for line in listed.stdout.splitlines():
        if "\t" not in line:
            continue
        sha = line.split("\t", 1)[0].strip()
        if SHA_RE.fullmatch(sha) and sha not in seen:
            seen.add(sha)
            shas.append(sha)
    if not shas:
        return []
    known = run_git(repo_root, "cat-file", "--batch-check=%(objectname) %(objecttype)", stdin="".join(f"{s}\n" for s in shas))
    if known.returncode != 0:
        return None
    return [line.split(" ", 1)[0] for line in known.stdout.splitlines() if line.endswith(" commit")]


def has_octopus_merge(repo_root: Path, commits: list[str]) -> bool | None:
    """待推送提交里是否有三个及以上双亲的合并；git 出错返回 None。"""
    res = run_git(
        repo_root,
        "--no-replace-objects",
        "rev-list",
        "--no-walk",
        "--min-parents=3",
        "--stdin",
        stdin="".join(f"{sha}\n" for sha in commits),
    )
    if res.returncode != 0:
        return None
    return bool(res.stdout.strip())


def scan_push(repo_root: Path, dest: str, rows: list[str]) -> int:
    try:
        privacy_gate = load_privacy_gate()
        dest_kind = privacy_gate.push_destination(dest)
    except Exception as exc:
        print(f"secret_gate: 无法加载隐私闸的推送地址判断（{type(exc).__name__}），推不了", file=sys.stderr)
        return 2
    if dest_kind == "local":
        return 0
    if dest_kind != "network":
        print("secret_gate: 不支持带传输前缀或认不出的推送地址，推不了", file=sys.stderr)
        return 2
    pushed = []
    for row in rows:
        match = PUSH_ROW.fullmatch(row)
        if match is None:
            print("secret_gate: 标准输入不是 git 给推送钩子的引用行，推不了", file=sys.stderr)
            return 2
        if set(match["new"]) != {"0"}:
            pushed.append(match)
    if not pushed:
        return 0

    resolved = require_gitleaks_and_config(repo_root)
    if resolved is None:
        return 2
    binary, config = resolved

    present = destination_commits(repo_root, dest)
    if present is None:
        print("secret_gate: 读不到目的地现在的引用（git ls-remote 失败），不知道哪些提交要扫，推不了", file=sys.stderr)
        return 2

    try:
        tags = privacy_gate.inspect_pushed_refs(privacy_gate.Gate(repo_root), [match["new"] for match in pushed])
    except Exception:
        print("secret_gate: 检查推送引用失败，推不了", file=sys.stderr)
        return 2
    if tags is None:
        print("secret_gate: 推送的引用对象缺失或剥开标签后不是提交，推不了", file=sys.stderr)
        return 2

    revs = [match["new"] for match in pushed] + [f"^{sha}" for sha in present]
    listed = run_git(repo_root, "--no-replace-objects", "rev-list", "--stdin", stdin="".join(f"{rev}\n" for rev in revs))
    if listed.returncode != 0:
        print("secret_gate: 算不出将要推送的提交（git rev-list 失败），推不了", file=sys.stderr)
        return 2
    pending = listed.stdout.split()

    all_findings: list[dict[str, object]] = []
    if pending:
        octopus = has_octopus_merge(repo_root, pending)
        if octopus is None:
            print("secret_gate: 检查待推送提交的双亲数量失败（git rev-list 失败），推不了", file=sys.stderr)
            return 2
        if octopus:
            print("secret_gate: 待推送的提交包含三个及以上双亲的合并，无法扫描净改动，请改用两个双亲的合并", file=sys.stderr)
            return 2

        for start in range(0, len(pending), PUSH_BATCH_SIZE):
            batch = pending[start : start + PUSH_BATCH_SIZE]
            # `--remerge-diff` 只比对合并提交相对双亲自动合并结果的净改动：既拦住合并本身新增或解决冲突写入的密钥，
            # 也不把目的地早已存在的旁支旧提交重报一遍（需要 git 2.36+）。
            log_opts = "--no-walk=unsorted --remerge-diff " + " ".join(batch)
            code, findings = run_gitleaks(binary, repo_root, config, [f"--log-opts={log_opts}"])
            if code == 2:
                return 2
            if code == 1:
                all_findings.extend(findings)

    if all_findings:
        report_findings(repo_root, all_findings)
        return 1

    segments: list[tuple[str, str]] = []
    if pending:
        msg_segments = commit_message_segments(repo_root, pending, prefix="secret_gate")
        if msg_segments is None:
            return 2
        segments.extend(msg_segments)
    for tag_sha, _tagger_email, tag_msg in tags:
        segments.append((f"标签 {tag_sha[:12]} 的说明", tag_msg))
    ref_wheres: set[str] = set()
    for index, match in enumerate(pushed, 1):
        where = f"推送的第 {index} 个引用名"
        ref_wheres.add(where)
        segments.append((where, match["ref"]))

    code, text_findings = scan_texts(binary, config, segments, prefix="secret_gate")
    if code == 2:
        return 2
    if text_findings:
        for item in text_findings:
            if item.get("File") in ref_wheres:
                item["StartLine"] = None
        report_findings(repo_root, text_findings)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    args = sys.argv[1:] if argv is None else argv
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, encoding="utf-8", errors="replace")
    if top.returncode != 0 or not top.stdout.strip():
        print("secret_gate: 不在 git 检出里，不放行", file=sys.stderr)
        return 2
    repo_root = Path(top.stdout.strip())
    if not args:
        return scan_staged(repo_root)
    if len(args) == 2 and args[0] == "message":
        return scan_message(repo_root, Path(args[1]))
    if len(args) == 2 and args[0] == "push":
        rows = sys.stdin.buffer.read().decode("utf-8", "replace").splitlines()
        return scan_push(repo_root, args[1], rows)
    print("用法：secret_gate.py | message <说明文件> | push <推送地址>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
