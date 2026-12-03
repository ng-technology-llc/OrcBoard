#!/usr/bin/env python3
"""下载并校验固定版本的 gitleaks，装进 `${XDG_CACHE_HOME:-~/.cache}/orcboard/gitleaks/<版本>/gitleaks`。

仅使用 Python 标准库。成功时在标准输出打印装好的可执行文件路径并退出 0；
已安装且版本相符时不联网直接打印路径并退出 0；
平台不支持、下载失败或 sha256 校验不符时清理临时下载物并退出非 0，不在缓存目录留下可执行文件。
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
import platform
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request

sys.dont_write_bytecode = True

VERSION = "8.30.1"
RELEASE_BASE_URL = f"https://github.com/gitleaks/gitleaks/releases/download/v{VERSION}"
DOWNLOAD_TIMEOUT = 60

# 来自 gitleaks v8.30.1 官方 gitleaks_8.30.1_checksums.txt
ASSETS: dict[tuple[str, str], tuple[str, str]] = {
    ("Linux", "x86_64"): (
        f"gitleaks_{VERSION}_linux_x64.tar.gz",
        "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb",
    ),
    ("Linux", "amd64"): (
        f"gitleaks_{VERSION}_linux_x64.tar.gz",
        "551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb",
    ),
    ("Linux", "aarch64"): (
        f"gitleaks_{VERSION}_linux_arm64.tar.gz",
        "e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080",
    ),
    ("Linux", "arm64"): (
        f"gitleaks_{VERSION}_linux_arm64.tar.gz",
        "e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080",
    ),
    ("Darwin", "x86_64"): (
        f"gitleaks_{VERSION}_darwin_x64.tar.gz",
        "dfe101a4db2255fc85120ac7f3d25e4342c3c20cf749f2c20a18081af1952709",
    ),
    ("Darwin", "amd64"): (
        f"gitleaks_{VERSION}_darwin_x64.tar.gz",
        "dfe101a4db2255fc85120ac7f3d25e4342c3c20cf749f2c20a18081af1952709",
    ),
    ("Darwin", "arm64"): (
        f"gitleaks_{VERSION}_darwin_arm64.tar.gz",
        "b40ab0ae55c505963e365f271a8d3846efbc170aa17f2607f13df610a9aeb6a5",
    ),
    ("Darwin", "aarch64"): (
        f"gitleaks_{VERSION}_darwin_arm64.tar.gz",
        "b40ab0ae55c505963e365f271a8d3846efbc170aa17f2607f13df610a9aeb6a5",
    ),
}


def target_binary() -> Path:
    """返回固定版本 gitleaks 的默认缓存安装路径。"""
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    cache_root = Path(os.path.expanduser(xdg)) if xdg else (Path.home() / ".cache")
    return cache_root / "orcboard" / "gitleaks" / VERSION / "gitleaks"


def is_pinned_binary(path: Path) -> bool:
    """目标路径存在、可执行且报告的版本等于 VERSION 时返回 True。"""
    if not path.is_file() or not os.access(path, os.X_OK):
        return False
    try:
        res = subprocess.run(
            [str(path), "version"],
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


def download_and_verify(url: str, expected_sha256: str, archive_path: Path) -> str | None:
    """通过 urllib 下载到临时压缩包并计算 sha256；校验相符返回 None，否则返回错误信息。"""
    req = urllib.request.Request(url, headers={"User-Agent": "orcboard-get-gitleaks"})
    hasher = hashlib.sha256()
    try:
        with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT) as resp, open(archive_path, "wb") as out:
            while True:
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                hasher.update(chunk)
                out.write(chunk)
    except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
        return f"下载失败：{exc}"
    digest = hasher.hexdigest().lower()
    if digest != expected_sha256.lower():
        return f"sha256 校验不符：期望 {expected_sha256}，实际 {digest}"
    return None


def extract_binary(archive_path: Path, dest_binary: Path) -> str | None:
    """从校验通过的 tar.gz 抽出 gitleaks 可执行文件并原子落盘；失败返回错误信息。"""
    tmp_dest: Path | None = None
    try:
        with tarfile.open(archive_path, "r:gz") as tf:
            member = next(
                (m for m in tf.getmembers() if m.isfile() and m.name.removeprefix("./") == "gitleaks"),
                None,
            )
            if member is None:
                return "发行包里找不到 gitleaks 可执行文件"
            src = tf.extractfile(member)
            if src is None:
                return "无法读取发行包里的 gitleaks 文件"
            dest_binary.parent.mkdir(parents=True, exist_ok=True)
            tmp_dest = dest_binary.parent / f".gitleaks.tmp.{os.getpid()}"
            with src, open(tmp_dest, "wb") as dst:
                while True:
                    chunk = src.read(64 * 1024)
                    if not chunk:
                        break
                    dst.write(chunk)
            os.chmod(tmp_dest, 0o755)
            os.replace(tmp_dest, dest_binary)
            tmp_dest = None
            return None
    except (tarfile.TarError, OSError) as exc:
        return f"解压失败：{exc}"
    finally:
        if tmp_dest is not None:
            try:
                tmp_dest.unlink(missing_ok=True)
            except OSError:
                pass


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    args = sys.argv[1:] if argv is None else argv
    if args in (["-h"], ["--help"]):
        print("用法：python3 tools/get_gitleaks.py")
        return 0
    if args:
        print("get_gitleaks: 不接受额外参数（用法：python3 tools/get_gitleaks.py）", file=sys.stderr)
        return 2

    system = platform.system()
    machine = platform.machine().lower()
    asset = ASSETS.get((system, machine))
    if asset is None:
        print(f"get_gitleaks: 不支持的平台 {system} {machine}（只支持 Linux 与 macOS 的 x86_64、arm64）", file=sys.stderr)
        return 1

    dest_binary = target_binary()
    if is_pinned_binary(dest_binary):
        print(dest_binary)
        return 0

    asset_name, expected_sha256 = asset
    url = f"{RELEASE_BASE_URL}/{asset_name}"
    with tempfile.TemporaryDirectory(prefix="orcboard-gitleaks-") as tmp_dir:
        archive_path = Path(tmp_dir) / asset_name
        err = download_and_verify(url, expected_sha256, archive_path)
        if err is not None:
            try:
                dest_binary.unlink(missing_ok=True)
            except OSError:
                pass
            print(f"get_gitleaks: {err}，已删除下载物", file=sys.stderr)
            return 1
        err = extract_binary(archive_path, dest_binary)
        if err is not None:
            try:
                dest_binary.unlink(missing_ok=True)
            except OSError:
                pass
            print(f"get_gitleaks: {err}", file=sys.stderr)
            return 1

    print(dest_binary)
    return 0


if __name__ == "__main__":
    sys.exit(main())
