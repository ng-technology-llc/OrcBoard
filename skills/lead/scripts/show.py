#!/usr/bin/env python3
"""Publish local Markdown, HTML, image, PDF, or MP4 files to the board's `/show/` directory and print a link (#2273)."""
from __future__ import annotations

import argparse
import html
import json
import os
import re
import secrets
import shutil
import stat
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

sys.dont_write_bytecode = True

DEFAULT_PORT = 7788
MAX_AGE_SECONDS = 7 * 86400
TOKEN_LENGTH = 16
# Exclude leading '-' so `show.py --token <token>` works without `=` if copied from docs.
TOKEN_FIRST_ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_"
TOKEN_ALPHABET = TOKEN_FIRST_ALPHABET + "-"
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")

MARKDOWN_EXTENSIONS = {".md", ".markdown"}
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".svg"}
VERBATIM_EXTENSIONS = {".html", ".htm", ".png", ".jpg", ".jpeg", ".svg", ".pdf", ".txt", ".css", ".mp4"}
SUPPORTED_EXTENSIONS = MARKDOWN_EXTENSIONS | VERBATIM_EXTENSIONS
ALLOWED_SCHEMES = {"http", "https", "mailto"}

SINGLE_PAGE_META_RE = re.compile(r'<meta\s+name="show-single-page"\s+content="([^"]+)"\s*/?>\n?', re.IGNORECASE)
SHOW_TITLE_META_RE = re.compile(r'<meta\s+name="show-title"\s+content="([^"]+)"\s*/?>', re.IGNORECASE)
HTML_TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title\s*>", re.IGNORECASE | re.DOTALL)
HTML_H1_RE = re.compile(r"<h1\b[^>]*>(.*?)</h1\s*>", re.IGNORECASE | re.DOTALL)

FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})(.*)$")
ATX_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})(?:\s+(.*?))?\s*$")
HR_RE = re.compile(r"^\s{0,3}(?:(\*\s*){3,}|(-\s*){3,}|(_\s*){3,})\s*$")
UL_ITEM_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
OL_ITEM_RE = re.compile(r"^(\s*)(\d+)[.)]\s+(.*)$")
BLOCKQUOTE_RE = re.compile(r"^\s{0,3}>\s?(.*)$")
TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{1,}:?\s*(?:\|\s*:?-{1,}:?\s*)+\|?\s*$")

PAGE_CSS = """\
:root { color-scheme: light; }
* { box-sizing: border-box; }
body {
  margin: 0; padding: 16px 14px 40px; background: #f6f5f2; color: #1f2328;
  font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  font-size: 17px; line-height: 1.7; -webkit-text-size-adjust: 100%;
}
main {
  max-width: 780px; margin: 0 auto; background: #fff; border-radius: 14px;
  padding: 20px 18px 26px; box-shadow: 0 1px 3px rgba(0, 0, 0, 0.06);
}
h1, h2, h3, h4, h5, h6 { line-height: 1.35; margin: 1.25em 0 0.55em; color: #111827; }
h1 { font-size: 1.45em; margin-top: 0; }
h2 { font-size: 1.22em; }
h3 { font-size: 1.08em; }
p, li { overflow-wrap: anywhere; }
p { margin: 0.75em 0; }
a { color: #0969da; text-decoration: none; overflow-wrap: anywhere; }
a:hover { text-decoration: underline; }
ul, ol { margin: 0.7em 0; padding-left: 1.45em; }
li { margin: 0.3em 0; }
blockquote {
  margin: 0.9em 0; padding: 8px 14px; border-left: 3px solid #cbd5e1;
  background: #f8fafc; color: #475569; border-radius: 0 8px 8px 0;
}
blockquote > :first-child { margin-top: 0; }
blockquote > :last-child { margin-bottom: 0; }
pre {
  margin: 0.9em 0; padding: 12px 14px; background: #f6f8fa; border: 1px solid #e5e7eb;
  border-radius: 10px; font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
  font-size: 14px; line-height: 1.6; white-space: pre-wrap; word-break: break-word;
  overflow-wrap: anywhere; overflow-x: auto;
}
code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 0.9em; }
:not(pre) > code { background: #f0f2f5; padding: 2px 5px; border-radius: 5px; overflow-wrap: anywhere; }
.table-wrap {
  width: 100%; overflow-x: auto; -webkit-overflow-scrolling: touch;
  margin: 0.9em 0; border: 1px solid #e5e7eb; border-radius: 8px;
}
table { border-collapse: collapse; width: max-content; min-width: 100%; font-size: 15px; line-height: 1.5; }
th, td { border-bottom: 1px solid #e5e7eb; border-right: 1px solid #e5e7eb; padding: 8px 11px; text-align: left; vertical-align: top; }
th:last-child, td:last-child { border-right: none; }
tr:last-child td { border-bottom: none; }
th { background: #f6f8fa; font-weight: 600; }
img { max-width: 100%; height: auto; display: block; margin: 10px 0; border-radius: 8px; border: 1px solid #e5e7eb; }
hr { border: none; border-top: 1px solid #e5e7eb; margin: 1.4em 0; }
.file-list { display: flex; flex-direction: column; gap: 14px; margin-top: 16px; }
.file-card { border: 1px solid #e5e7eb; border-radius: 12px; padding: 14px 16px; background: #fafaf9; }
.file-card-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline; gap: 8px; }
.file-card-title { font-weight: 600; font-size: 1.02em; }
.file-card-meta { color: #6b7280; font-size: 13px; }
.file-card img { margin-bottom: 0; }
.missing-img { color: #b45309; font-size: 0.92em; }
"""


class ShowError(Exception):
    """User-facing validation or environment failure."""


def _env_path(var: str, default: str) -> Path:
    raw = os.environ.get(var, "").strip()
    return Path(raw or default).expanduser()


def board_port() -> int:
    raw = os.environ.get("ORCBOARD_PORT", str(DEFAULT_PORT)).strip() or str(DEFAULT_PORT)
    try:
        port = int(raw)
    except ValueError as exc:
        raise ShowError(f"ORCBOARD_PORT 无效：{raw!r}") from exc
    if not (1 <= port <= 65535):
        raise ShowError(f"ORCBOARD_PORT 超出范围：{port}")
    return port


def check_board_running(port: int) -> None:
    url = f"http://127.0.0.1:{port}/api/health"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    request = urllib.request.Request(url, method="GET")
    try:
        with opener.open(request, timeout=3.0) as response:
            status = getattr(response, "status", response.getcode())
            if status != 200:
                raise ShowError(f"看板未就绪（{url} 返回状态 {status}），请先启动看板后再试。")
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
            if not isinstance(payload, dict) or "ok" not in payload:
                raise ShowError(f"看板健康接口响应异常（{url}），请先确认看板服务正常。")
    except ShowError:
        raise
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, TimeoutError, ValueError) as exc:
        raise ShowError(f"看板未在 127.0.0.1:{port} 运行（{exc}），请先启动看板后再试。") from exc


def resolve_host(cli_host: str | None) -> str | None:
    for candidate in (cli_host, os.environ.get("ORCBOARD_SHOW_HOST")):
        if candidate and candidate.strip():
            cleaned = candidate.strip().removeprefix("https://").removeprefix("http://").rstrip("/")
            if cleaned:
                return cleaned
    config_path = _env_path("ORCBOARD_REMOTE_CONFIG", "~/.config/orcboard/remote.json")
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    hosts = raw.get("hosts") if isinstance(raw, dict) else None
    if not isinstance(hosts, list):
        return None
    for item in hosts:
        if isinstance(item, str):
            host = item.strip()
            if host and host.lower().endswith(".ts.net"):
                return host
    return None


def cleanup_expired_token_dirs(root: Path, now: float) -> None:
    """Remove token directories under `root` older than 7 days, following pastes.py:51-66."""
    cutoff = now - MAX_AGE_SECONDS
    try:
        entries = list(root.iterdir())
    except OSError:
        return
    for path in entries:
        if not TOKEN_RE.fullmatch(path.name):
            continue
        try:
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode) and info.st_mtime < cutoff:
                shutil.rmtree(path)
        except OSError:
            continue


def validate_token(token: str) -> None:
    if not TOKEN_RE.fullmatch(token):
        raise ShowError(f"随机串格式不合格（需为 8-64 位字母、数字、下划线或短横线）：{token!r}")


def verify_inside_dir(parent: Path, child: Path) -> None:
    if os.path.dirname(os.path.realpath(child)) != os.path.realpath(parent):
        raise ShowError(f"目标路径越界：{child}")


def sanitize_filename(raw_name: str, *, force_ext: str | None = None, default_stem: str = "file") -> str:
    """Return a flat, safe filename with lowercase extension and no leading dot."""
    base = raw_name.replace("\x00", "").replace("/", "-").replace("\\", "-")
    p = Path(base)
    ext = (force_ext if force_ext is not None else p.suffix).lower()
    if ext == ".htm":
        ext = ".html"
    stem = p.stem if p.suffix else base
    while ".." in stem:
        stem = stem.replace("..", ".")
    stem = stem.strip(". ") or default_stem
    return f"{stem}{ext}"


def allocate_output_name(
    token_dir: Path,
    desired_name: str,
    *,
    content_bytes: bytes | None = None,
    avoid_names: set[str] | None = None,
) -> str:
    """Choose a non-colliding filename inside `token_dir` (reusing identical bytes when provided)."""
    avoid = avoid_names or set()
    p = Path(desired_name)
    stem, ext = ("page-index" if desired_name.lower() == "index.html" else p.stem), p.suffix.lower()
    candidate = f"{stem}{ext}"
    counter = 2
    while True:
        target = token_dir / candidate
        if candidate not in avoid:
            if not target.exists() and not target.is_symlink():
                return candidate
            if content_bytes is not None and target.is_file() and not target.is_symlink():
                try:
                    if target.read_bytes() == content_bytes:
                        return candidate
                except OSError:
                    pass
        candidate = f"{stem}-{counter}{ext}"
        counter += 1


def write_inside_dir(token_dir: Path, filename: str, data: bytes) -> Path:
    if "/" in filename or "\\" in filename or ".." in filename or filename.startswith(".") or "\x00" in filename:
        raise ShowError(f"非法输出文件名：{filename!r}")
    target = token_dir / filename
    if target.is_symlink():
        raise ShowError(f"拒绝写入符号链接：{target}")
    verify_inside_dir(token_dir, target)
    target.write_bytes(data)
    return target


def is_safe_href(raw_url: str) -> str | None:
    cleaned = re.sub(r"[\x00-\x1f\x7f]", "", raw_url.strip()).strip("<>").strip()
    if not cleaned or cleaned.startswith("//"):
        return None
    scheme = urlsplit(cleaned).scheme
    if scheme and scheme.lower() not in ALLOWED_SCHEMES:
        return None
    return cleaned


def split_link_target(raw: str) -> tuple[str, str | None]:
    text = raw.strip()
    if text.startswith("<") and ">" in text:
        url, rest = text[1:].split(">", 1)
        rest = rest.strip()
        if len(rest) >= 2 and rest[0] == rest[-1] and rest[0] in "\"'":
            return url.strip(), rest[1:-1]
        return url.strip(), None
    m = re.match(r'^(\S+)(?:\s+(?:"([^"]*)"|\'([^\']*)\'))?\s*$', text)
    if m:
        return m.group(1), (m.group(2) if m.group(2) is not None else m.group(3))
    return text, None


def _is_word_char(ch: str) -> bool:
    return ch.isalnum() or ch == "_"


def _find_closing(text: str, start: int, open_ch: str, close_ch: str) -> int:
    depth = 0
    i = start
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            i += 2
            continue
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            if depth == 0:
                return i
            depth -= 1
        i += 1
    return -1


def _extract_bracket_target(text: str, start: int) -> tuple[str, str, int] | None:
    close_b = _find_closing(text, start, "[", "]")
    if close_b != -1 and close_b + 1 < len(text) and text[close_b + 1] == "(":
        close_p = _find_closing(text, close_b + 2, "(", ")")
        if close_p != -1:
            return text[start:close_b], text[close_b + 2 : close_p], close_p + 1
    return None


class MarkdownRenderer:
    """Standard-library Markdown-to-HTML renderer that escapes all raw HTML and flattens local images."""

    def __init__(self, md_dir: Path, token_dir: Path, copied_images: dict[Path, str]) -> None:
        self.md_dir = md_dir
        self.token_dir = token_dir
        self.copied_images = copied_images

    def _resolve_local_image(self, raw_ref: str) -> str | None:
        decoded = unquote(raw_ref)
        if not decoded or "\x00" in decoded:
            return None
        candidate = (self.md_dir / decoded).resolve()
        if not candidate.is_file() or candidate.suffix.lower() not in IMAGE_EXTENSIONS:
            return None
        if candidate in self.copied_images:
            return self.copied_images[candidate]
        data = candidate.read_bytes()
        safe_name = sanitize_filename(candidate.name, default_stem="image")
        flat_name = allocate_output_name(self.token_dir, safe_name, content_bytes=data, avoid_names={"index.html"})
        write_inside_dir(self.token_dir, flat_name, data)
        self.copied_images[candidate] = flat_name
        return flat_name

    def _render_image(self, alt: str, raw_target: str) -> str:
        url, title = split_link_target(raw_target)
        parsed = urlsplit(re.sub(r"[\x00-\x1f\x7f]", "", url.strip()))
        title_attr = f' title="{html.escape(title, quote=True)}"' if title else ""
        if parsed.scheme.lower() in {"http", "https"}:
            return f'<img src="{html.escape(url.strip(), quote=True)}" alt="{html.escape(alt, quote=True)}"{title_attr}>'
        if parsed.scheme:
            return f'<span class="missing-img">[已忽略不支持的图片地址：{html.escape(alt or url)}]</span>'
        flat_name = self._resolve_local_image(url.strip())
        if flat_name is None:
            return f'<span class="missing-img">[图片不存在：{html.escape(alt or url)}]</span>'
        src = quote(flat_name, safe="-._~")
        return f'<img src="{html.escape(src, quote=True)}" alt="{html.escape(alt, quote=True)}"{title_attr}>'

    def render_inline(self, text: str) -> str:
        out: list[str] = []
        i, n = 0, len(text)
        delim_specs = (
            ("***", "<strong><em>", "</em></strong>", False),
            ("___", "<strong><em>", "</em></strong>", True),
            ("**", "<strong>", "</strong>", False),
            ("__", "<strong>", "</strong>", True),
            ("~~", "<del>", "</del>", False),
        )
        while i < n:
            ch = text[i]
            if ch == "\\" and i + 1 < n and text[i + 1] in "\\`*_{}[]()#+-.!|>~":
                out.append(html.escape(text[i + 1], quote=True))
                i += 2
                continue
            if ch == "`":
                j = i
                while j < n and text[j] == "`":
                    j += 1
                end = text.find(text[i:j], j)
                if end != -1:
                    code_text = text[j:end]
                    if len(code_text) >= 2 and code_text.startswith(" ") and code_text.endswith(" ") and code_text.strip():
                        code_text = code_text[1:-1]
                    out.append(f"<code>{html.escape(code_text, quote=True)}</code>")
                    i = end + (j - i)
                    continue
            if ch == "!" and i + 1 < n and text[i + 1] == "[":
                parsed = _extract_bracket_target(text, i + 2)
                if parsed is not None:
                    alt, target, nxt = parsed
                    out.append(self._render_image(alt, target))
                    i = nxt
                    continue
            if ch == "[":
                parsed = _extract_bracket_target(text, i + 1)
                if parsed is not None:
                    label, raw_target, nxt = parsed
                    url, title = split_link_target(raw_target)
                    safe = is_safe_href(url)
                    rendered_label = self.render_inline(label)
                    if safe is not None:
                        title_attr = f' title="{html.escape(title, quote=True)}"' if title else ""
                        out.append(f'<a href="{html.escape(safe, quote=True)}"{title_attr}>{rendered_label}</a>')
                    else:
                        out.append(rendered_label)
                    i = nxt
                    continue
            matched_delim = False
            for marker, open_tag, close_tag, word_bound in delim_specs:
                if text.startswith(marker, i) and (not word_bound or i == 0 or not _is_word_char(text[i - 1])):
                    end = text.find(marker, i + len(marker))
                    if end > i + len(marker) and (
                        not word_bound or end + len(marker) >= n or not _is_word_char(text[end + len(marker)])
                    ):
                        out.append(f"{open_tag}{self.render_inline(text[i + len(marker) : end])}{close_tag}")
                        i = end + len(marker)
                        matched_delim = True
                        break
            if matched_delim:
                continue
            if ch in {"*", "_"} and (ch == "*" or i == 0 or not _is_word_char(text[i - 1])) and i + 1 < n and not text[i + 1].isspace():
                end, found = i + 1, -1
                while (pos := text.find(ch, end)) != -1:
                    if pos > i + 1 and not text[pos - 1].isspace() and not text.startswith(ch * 2, pos):
                        if ch == "*" or pos + 1 >= n or not _is_word_char(text[pos + 1]):
                            found = pos
                            break
                    end = pos + 1
                if found != -1:
                    out.append(f"<em>{self.render_inline(text[i + 1 : found])}</em>")
                    i = found + 1
                    continue
            out.append(html.escape(ch, quote=True))
            i += 1
        return "".join(out)

    @staticmethod
    def _split_table_row(line: str) -> list[str]:
        s = line.strip()
        if s.startswith("|"):
            s = s[1:]
        if s.endswith("|") and not s.endswith("\\|"):
            s = s[:-1]
        cells, buf, i = [], [], 0
        while i < len(s):
            if s[i] == "\\" and i + 1 < len(s) and s[i + 1] == "|":
                buf.append("|")
                i += 2
            elif s[i] == "|":
                cells.append("".join(buf).strip())
                buf = []
                i += 1
            else:
                buf.append(s[i])
                i += 1
        cells.append("".join(buf).strip())
        return cells

    def _is_block_start(self, lines: list[str], idx: int) -> bool:
        line = lines[idx]
        if any(p.match(line) for p in (FENCE_RE, ATX_HEADING_RE, HR_RE, BLOCKQUOTE_RE, UL_ITEM_RE, OL_ITEM_RE)):
            return True
        return idx + 1 < len(lines) and "|" in line and bool(TABLE_SEP_RE.match(lines[idx + 1]))

    def _render_table(self, lines: list[str], i: int) -> tuple[str, int]:
        headers = self._split_table_row(lines[i])
        sep_cells = self._split_table_row(lines[i + 1])
        aligns = [
            "center" if (c := sep_cells[k].strip() if k < len(sep_cells) else "").startswith(":") and c.endswith(":")
            else "right" if c.endswith(":") else "left"
            for k in range(len(headers))
        ]
        i += 2
        rows: list[list[str]] = []
        while i < len(lines) and lines[i].strip() and "|" in lines[i] and not FENCE_RE.match(lines[i]):
            rows.append(self._split_table_row(lines[i]))
            i += 1
        thead = "".join(f'<th style="text-align:{aligns[k]}">{self.render_inline(cell)}</th>' for k, cell in enumerate(headers))
        tbody = "".join(
            "<tr>" + "".join(
                f'<td style="text-align:{aligns[k]}">{self.render_inline(row[k] if k < len(row) else "")}</td>'
                for k in range(len(headers))
            ) + "</tr>"
            for row in rows
        )
        return f'<div class="table-wrap"><table><thead><tr>{thead}</tr></thead><tbody>{tbody}</tbody></table></div>', i

    def _render_list(self, lines: list[str], i: int, ordered: bool, base_indent: int) -> tuple[str, int]:
        pattern = OL_ITEM_RE if ordered else UL_ITEM_RE
        tag = "ol" if ordered else "ul"
        items_html: list[str] = []
        while i < len(lines):
            cur = lines[i]
            if not cur.strip():
                nxt = pattern.match(lines[i + 1]) if i + 1 < len(lines) else None
                if nxt and len(nxt.group(1)) == base_indent:
                    i += 1
                    continue
                break
            m = pattern.match(cur)
            if not m or len(m.group(1)) != base_indent:
                break
            item_lines = [m.group(3) if ordered else m.group(2)]
            i += 1
            while i < len(lines) and lines[i].strip():
                nxt = lines[i]
                sub_m = UL_ITEM_RE.match(nxt) or OL_ITEM_RE.match(nxt)
                if sub_m:
                    if len(sub_m.group(1)) <= base_indent:
                        break
                    item_lines.append(nxt)
                    i += 1
                elif nxt.startswith(" " * (base_indent + 2)) or nxt.startswith("\t"):
                    item_lines.append(nxt.lstrip())
                    i += 1
                else:
                    break
            if any(UL_ITEM_RE.match(l) or OL_ITEM_RE.match(l) or FENCE_RE.match(l) for l in item_lines[1:]):
                sub_html, _ = self.render_blocks("\n".join(item_lines[1:]))
                items_html.append(f"<li>{self.render_inline(item_lines[0])}{sub_html}</li>")
            else:
                items_html.append(f"<li>{self.render_inline(' '.join(l.strip() for l in item_lines))}</li>")
        return f"<{tag}>{''.join(items_html)}</{tag}>", i

    def render_blocks(self, text: str) -> tuple[str, str | None]:
        """Render Markdown text to HTML body and extract the first H1 heading text if present."""
        lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        parts: list[str] = []
        first_h1: str | None = None
        i, n = 0, len(lines)

        while i < n:
            line = lines[i]
            if not line.strip():
                i += 1
                continue
            if fence := FENCE_RE.match(line):
                marker = fence.group(1)
                lang = fence.group(2).strip().split()[0] if fence.group(2).strip() else ""
                code_lines: list[str] = []
                i += 1
                while i < n:
                    if len(lines[i].strip()) >= len(marker) and set(lines[i].strip()) == {marker[0]}:
                        i += 1
                        break
                    code_lines.append(lines[i])
                    i += 1
                lang_attr = f' class="language-{html.escape(lang, quote=True)}"' if lang else ""
                parts.append(f"<pre><code{lang_attr}>{html.escape(chr(10).join(code_lines), quote=True)}</code></pre>")
                continue
            if heading := ATX_HEADING_RE.match(line):
                level = len(heading.group(1))
                raw_title = re.sub(r"\s+#+\s*$", "", (heading.group(2) or "").strip()).strip()
                if level == 1 and first_h1 is None and raw_title:
                    first_h1 = raw_title
                parts.append(f"<h{level}>{self.render_inline(raw_title)}</h{level}>")
                i += 1
                continue
            if HR_RE.match(line):
                parts.append("<hr>")
                i += 1
                continue
            if i + 1 < n and "|" in line and TABLE_SEP_RE.match(lines[i + 1]):
                table_html, i = self._render_table(lines, i)
                parts.append(table_html)
                continue
            if BLOCKQUOTE_RE.match(line):
                quote_lines: list[str] = []
                while i < n:
                    if qm := BLOCKQUOTE_RE.match(lines[i]):
                        quote_lines.append(qm.group(1))
                    elif lines[i].strip() and not self._is_block_start(lines, i):
                        quote_lines.append(lines[i])
                    else:
                        break
                    i += 1
                inner_html, _ = self.render_blocks("\n".join(quote_lines))
                parts.append(f"<blockquote>{inner_html}</blockquote>")
                continue
            if (ol := OL_ITEM_RE.match(line)) or (ul := UL_ITEM_RE.match(line)):
                list_html, i = self._render_list(lines, i, ol is not None, len((ol or ul).group(1)))
                parts.append(list_html)
                continue

            para_lines: list[str] = []
            while i < n and lines[i].strip() and not self._is_block_start(lines, i):
                para_lines.append(lines[i].strip())
                i += 1
            parts.append(f"<p>{self.render_inline(' '.join(para_lines))}</p>")

        return "\n".join(parts), first_h1


def wrap_html_document(title: str, body_html: str, *, extra_meta: list[tuple[str, str]] | None = None) -> str:
    meta_lines = "".join(
        f'<meta name="{html.escape(name, quote=True)}" content="{html.escape(val, quote=True)}">\n'
        for name, val in (extra_meta or [])
    )
    return (
        "<!DOCTYPE html>\n<html lang=\"zh-CN\">\n<head>\n<meta charset=\"utf-8\">\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
        f"{meta_lines}<title>{html.escape(title)}</title>\n<style>\n{PAGE_CSS}</style>\n"
        f"</head>\n<body>\n<main>\n{body_html}\n</main>\n</body>\n</html>\n"
    )


def extract_html_label(path: Path) -> str:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return path.name
    for pattern in (HTML_H1_RE, HTML_TITLE_RE):
        if match := pattern.search(raw):
            cleaned = html.unescape(re.sub(r"<[^>]*>", "", match.group(1))).strip()
            if cleaned:
                return cleaned
    return path.name


def extract_saved_title(index_path: Path) -> str | None:
    if not index_path.is_file() or index_path.is_symlink():
        return None
    try:
        text = index_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = SHOW_TITLE_META_RE.search(text)
    return html.unescape(m.group(1)).strip() or None if m else None


def promote_single_page_if_needed(token_dir: Path) -> None:
    """When appending to a single-Markdown directory, move existing index.html to its own `.html` file."""
    index_path = token_dir / "index.html"
    if not index_path.is_file() or index_path.is_symlink():
        return
    try:
        text = index_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return
    match = SINGLE_PAGE_META_RE.search(text)
    if not match:
        return
    origin = sanitize_filename(html.unescape(match.group(1)), force_ext=".html", default_stem="note")
    target_name = allocate_output_name(token_dir, origin, avoid_names={"index.html"})
    write_inside_dir(token_dir, target_name, SINGLE_PAGE_META_RE.sub("", text, count=1).encode("utf-8"))
    index_path.unlink()


def render_markdown_to_html(
    src: Path,
    token_dir: Path,
    copied_images: dict[Path, str],
    *,
    cli_title: str | None,
    extra_meta: list[tuple[str, str]] | None = None,
) -> bytes:
    raw = src.read_text(encoding="utf-8", errors="replace")
    body_html, first_h1 = MarkdownRenderer(src.parent, token_dir, copied_images).render_blocks(raw)
    page_title = cli_title.strip() if cli_title and cli_title.strip() else (first_h1 or src.stem)
    if cli_title and cli_title.strip() and first_h1 is None:
        body_html = f"<h1>{html.escape(page_title)}</h1>\n{body_html}"
    return wrap_html_document(page_title, body_html, extra_meta=extra_meta).encode("utf-8")


def format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def build_directory_index(token_dir: Path, title: str, *, explicit_title: bool) -> bytes:
    entries = sorted(
        (p for p in token_dir.iterdir() if p.is_file() and not p.is_symlink() and p.name != "index.html" and not p.name.startswith(".")),
        key=lambda p: (
            0 if p.suffix.lower() == ".html" else 1 if p.suffix.lower() == ".pdf" else 2 if p.suffix.lower() in IMAGE_EXTENSIONS else 3,
            p.name.lower(),
        ),
    )
    cards: list[str] = []
    for path in entries:
        ext = path.suffix.lower()
        href = html.escape(quote(path.name, safe="-._~"), quote=True)
        escaped_name = html.escape(path.name)
        size_label = format_size(path.stat().st_size)
        if ext == ".html":
            label, meta, extra = html.escape(extract_html_label(path)), f"{escaped_name} · {size_label}", ""
        elif ext in IMAGE_EXTENSIONS:
            label, meta, extra = escaped_name, size_label, f'<a href="{href}"><img src="{href}" alt="{escaped_name}"></a>'
        elif ext == ".pdf":
            label, meta, extra = f"打开 PDF：{escaped_name}", size_label, ""
        else:
            label, meta, extra = escaped_name, size_label, ""
        cards.append(
            f'<div class="file-card"><div class="file-card-head">'
            f'<a class="file-card-title" href="{href}">{label}</a>'
            f'<span class="file-card-meta">{meta}</span></div>{extra}</div>'
        )
    body_html = f'<h1>{html.escape(title)}</h1>\n<div class="file-list">\n' + "\n".join(cards) + "\n</div>"
    extra_meta = [("show-title", title)] if explicit_title else None
    return wrap_html_document(title, body_html, extra_meta=extra_meta).encode("utf-8")


def validate_inputs(paths: list[str]) -> list[Path]:
    resolved: list[Path] = []
    for raw in paths:
        path = Path(raw).expanduser()
        if not path.is_file():
            raise ShowError(f"找不到文件：{raw}")
        if path.suffix.lower() not in SUPPORTED_EXTENSIONS:
            raise ShowError(f"不支持的文件类型：{raw}（支持 Markdown、HTML、图片、PDF、TXT、CSS、MP4）")
        resolved.append(path.resolve())
    return resolved


def prepare_token_dir(root: Path, token_arg: str | None) -> tuple[str, Path, bool]:
    if token_arg is not None:
        validate_token(token_arg)
        token_dir = root / token_arg
        if token_dir.is_symlink() or not token_dir.is_dir():
            raise ShowError(f"随机串目录不存在或不是目录：{token_arg}")
        verify_inside_dir(root, token_dir)
        return token_arg, token_dir, True

    root.mkdir(parents=True, exist_ok=True)
    cleanup_expired_token_dirs(root, time.time())
    while True:
        token = secrets.choice(TOKEN_FIRST_ALPHABET) + "".join(
            secrets.choice(TOKEN_ALPHABET) for _ in range(TOKEN_LENGTH - 1)
        )
        token_dir = root / token
        try:
            token_dir.mkdir(exist_ok=False)
            verify_inside_dir(root, token_dir)
            return token, token_dir, False
        except FileExistsError:
            continue


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="把文件放进看板「给你看」目录并打印分享链接（#2273）。")
    parser.add_argument("files", nargs="+", metavar="FILE", help="要分享的文件（.md/.html/图片/.pdf/.txt/.css/.mp4；视频连同引用它的 .html 一起传）")
    parser.add_argument("--title", help="多文件或单图/PDF 索引页标题")
    parser.add_argument("--token", help="已有随机串（往同一目录追加文件并重新生成 index.html）")
    parser.add_argument("--host", help="指定链接主机名（优先于 ORCBOARD_SHOW_HOST 和远程名单）")
    return parser


def run(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.token is not None:
            validate_token(args.token)
        inputs = validate_inputs(args.files)
        port = board_port()
        check_board_running(port)
        root = _env_path("ORCBOARD_SHOW_DIR", "~/.local/state/orcboard/show")
        token, token_dir, is_append = prepare_token_dir(root, args.token)

        saved_title = extract_saved_title(token_dir / "index.html") if is_append else None
        cli_title = args.title.strip() if args.title and args.title.strip() else None
        if is_append:
            promote_single_page_if_needed(token_dir)

        copied_images: dict[Path, str] = {}
        if not is_append and len(inputs) == 1 and inputs[0].suffix.lower() in MARKDOWN_EXTENSIONS:
            src = inputs[0]
            origin_name = sanitize_filename(src.name, force_ext=".html", default_stem="note")
            if origin_name.lower() == "index.html":
                origin_name = "note-index.html"
            meta = [("show-single-page", origin_name)] + ([("show-title", cli_title)] if cli_title else [])
            rendered = render_markdown_to_html(src, token_dir, copied_images, cli_title=cli_title, extra_meta=meta)
            write_inside_dir(token_dir, "index.html", rendered)
        else:
            for src in inputs:
                if src.suffix.lower() in MARKDOWN_EXTENSIONS:
                    desired = sanitize_filename(src.name, force_ext=".html", default_stem="note")
                    out_name = allocate_output_name(token_dir, desired, avoid_names={"index.html"})
                    rendered = render_markdown_to_html(
                        src, token_dir, copied_images, cli_title=cli_title if len(inputs) == 1 else None
                    )
                    write_inside_dir(token_dir, out_name, rendered)
                else:
                    data = src.read_bytes()
                    desired = sanitize_filename(src.name, default_stem="file")
                    out_name = allocate_output_name(token_dir, desired, content_bytes=data, avoid_names={"index.html"})
                    write_inside_dir(token_dir, out_name, data)

            effective_title = cli_title or saved_title or "查看内容"
            write_inside_dir(
                token_dir,
                "index.html",
                build_directory_index(token_dir, effective_title, explicit_title=bool(cli_title or saved_title)),
            )

        host = resolve_host(args.host)
        if host:
            print(f"https://{host}/show/{token}/")
        else:
            print(f"http://127.0.0.1:{port}/show/{token}/")
            print("提示：未找到可用远程主机名，以上链接仅限本机打开。", file=sys.stderr)
        return 0
    except (ShowError, OSError) as exc:
        print(f"show.py: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(run())
