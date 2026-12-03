"""tools/get_gitleaks.py 的测试（#1）：下载固定版本的 gitleaks，核对脚本里写的 sha256，装进
`${XDG_CACHE_HOME:-~/.cache}/orcboard/gitleaks/<版本>/gitleaks`。

脚本在进程内按 `__main__` 跑；下载拦在 urllib.request.OpenerDirector.open（urlopen、urlretrieve 都经过它），
返回一个做成发行包样子的 tar.gz，不联网。XDG_CACHE_HOME 和 HOME 指到每个测试自己的临时目录。
"""

import contextlib
import io
import os
import runpy
import shutil
import sys
import tarfile
import tempfile
import unittest
import urllib.request
import urllib.response
from email.message import Message
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "tools" / "get_gitleaks.py"


def fake_release_archive():
    """一个和 gitleaks 发行包同样结构的 tar.gz（gitleaks 可执行文件、LICENSE、README.md），字节对不上任何写死的校验值。"""
    members = (
        ("gitleaks", b"#!/bin/sh\necho 0.0.0-not-the-pinned-build\nexit 0\n", 0o755),
        ("LICENSE", b"MIT License\n\nCopyright (c) example\n", 0o644),
        ("README.md", b"# gitleaks\n\nRepackaged for the get_gitleaks tests.\n", 0o644),
    )
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, data, mode in members:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = mode
            info.mtime = 0
            archive.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def files_under(root):
    """root 下所有的文件（目录不算），相对路径排好序；root 不在时为空。"""
    root = Path(root)
    if not root.exists():
        return []
    return sorted(str(path.relative_to(root)) for path in root.rglob("*") if not path.is_dir())


class GetGitleaksTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="get-gitleaks-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cache = self.tmp / "cache"
        self.home = self.tmp / "home"
        self.home.mkdir()
        environ = mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.cache), "HOME": str(self.home)})
        environ.start()
        self.addCleanup(environ.stop)
        self.downloads = []
        self.payload = fake_release_archive()
        downloads, payload = self.downloads, self.payload

        def fake_open(opener, fullurl, data=None, timeout=None, *args, **kwargs):
            url = fullurl.get_full_url() if isinstance(fullurl, urllib.request.Request) else str(fullurl)
            downloads.append(url)
            headers = Message()
            headers["Content-Type"] = "application/octet-stream"
            headers["Content-Length"] = str(len(payload))
            return urllib.response.addinfourl(io.BytesIO(payload), headers, url, 200)

        opener = mock.patch.object(urllib.request.OpenerDirector, "open", fake_open)
        opener.start()
        self.addCleanup(opener.stop)

    def run_script(self, *argv):
        """按 `python3 tools/get_gitleaks.py` 的样子在进程内跑一次，返回（退出码，标准输出，标准错误）。"""
        self.assertTrue(SCRIPT.is_file(), "tools/get_gitleaks.py 还不存在")
        out_bytes, err_bytes = io.BytesIO(), io.BytesIO()
        out = io.TextIOWrapper(out_bytes, encoding="utf-8", errors="backslashreplace")
        err = io.TextIOWrapper(err_bytes, encoding="utf-8", errors="backslashreplace")
        code = 0
        with mock.patch.object(sys, "argv", [str(SCRIPT), *argv]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                runpy.run_path(str(SCRIPT), run_name="__main__")
            except SystemExit as exc:
                code = exc.code
        out.flush()
        err.flush()
        stdout, stderr = out_bytes.getvalue().decode("utf-8"), err_bytes.getvalue().decode("utf-8")
        if code is None:
            code = 0
        elif not isinstance(code, int):
            stderr += f"{code}\n"
            code = 1
        return code, stdout, stderr

    def assertNothingInstalled(self):
        self.assertEqual(files_under(self.cache), [], "缓存目录里留下了文件（下载物或可执行文件）")
        self.assertEqual(files_under(self.home / ".cache"), [], "~/.cache 里留下了文件")

    def test_checksum_mismatch_exits_nonzero_and_leaves_no_executable(self):
        """验收：发行包校验值对不上，tools/get_gitleaks.py 退出非 0，缓存目录里没有可执行文件（下载物也删掉）。"""
        code, stdout, stderr = self.run_script()
        self.assertTrue(any("gitleaks" in url for url in self.downloads),
                        f"没有去下载 gitleaks 发行包：{self.downloads}\n{stdout}{stderr}")
        self.assertNotEqual(code, 0, f"校验值对不上却退出 0\n{stdout}{stderr}")
        self.assertNothingInstalled()


if __name__ == "__main__":
    unittest.main()
