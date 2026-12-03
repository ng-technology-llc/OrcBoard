import { spaceText } from '../../model/text';

export const MD_TAGS: readonly string[] = [
  'a', 'b', 'blockquote', 'br', 'code', 'dd', 'del', 'dl', 'dt', 'em', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6',
  'hr', 'i', 'input', 'kbd', 'li', 'mark', 'ol', 'p', 'pre', 's', 'small', 'span', 'strong', 'sub', 'sup', 'table',
  'tbody', 'td', 'tfoot', 'th', 'thead', 'tr', 'u', 'ul',
] as const;

export const MD_ATTRS: readonly string[] = [
  'align', 'checked', 'class', 'colspan', 'disabled', 'href', 'rel', 'rowspan', 'target', 'title', 'type',
] as const;

export function safeHref(href: string | null | undefined): boolean {
  if (!href) return false;
  return /^(https?:|mailto:|#)/i.test(href.trim());
}

export function escapeHtml(s: string): string {
  return s.replace(/[&<>"']/g, (c) => {
    switch (c) {
      case '&':
        return '&amp;';
      case '<':
        return '&lt;';
      case '>':
        return '&gt;';
      case '"':
        return '&quot;';
      case "'":
        return '&#39;';
      default:
        return c;
    }
  });
}

const CJK = '⺀-⻿぀-ヿ㐀-䶿一-鿿豈-﫿';
const CJK_CLOSE = new RegExp(`([。！？，、；：…—）》」』】〕〉】”’]|[${CJK}])`);
const reDelimitedClose = /([*_]+)(.*?)\1/gm;

/**
 * CommonMark 将中文标点紧跟字母或符号的情况视为词内定界符而不加粗。
 * 对于中文标点结尾的加粗/斜体文本，将其预转换为 HTML 标签。
 */
export function cjkDelimiterText(text: string): string {
  const fence = /^ {0,3}(`{3,}|~{3,})/;
  let fenceMark: string | null = null;
  return text
    .split('\n')
    .map((line) => {
      const match = line.match(fence);
      if (fenceMark || match) {
        if (!fenceMark && match && match[1]) {
          fenceMark = match[1];
        } else if (
          match &&
          match[1] &&
          fenceMark &&
          match[1][0] === fenceMark[0] &&
          match[1].length >= fenceMark.length
        ) {
          fenceMark = null;
        }
        return line;
      }
      if (/^(?: {4,}|\t)/.test(line)) return line;
      return line
        .split(/(`+[^`]*`+)/g)
        .map((part, index) => {
          if (index % 2) return part;
          return part.replace(
            reDelimitedClose,
            (whole, mark: string, body: string, offset: number, source: string) => {
              if (![1, 2, 3].includes(mark.length) || !body || /^\s|\s$/.test(body)) {
                return whole;
              }
              const prefix = source.slice(0, offset);
              const slashMatch = prefix.match(/\\+$/);
              const slashes = slashMatch ? slashMatch[0].length : 0;
              if (slashes % 2) return whole;
              if (/[\p{L}\p{N}]$/u.test(prefix) && mark[0] === '_') return whole;
              if (!CJK_CLOSE.test(body.slice(-1))) return whole;
              const after = source[offset + whole.length];
              if (!after || /\s/.test(after) || after === mark[0]) return whole;
              const tags =
                mark.length === 1 ? ['em'] : mark.length === 2 ? ['strong'] : ['strong', 'em'];
              return tags.reduce((html, tag) => `<${tag}>${html}</${tag}>`, body);
            },
          );
        })
        .join('');
    })
    .join('\n');
}

/**
 * 对 Markdown 生成的 HTML 进行安全清洗：
 * 1. 图片转为普通文本链接，不自动加载远程资源；
 * 2. 移除所有表单、按钮和非复选框输入控件，任务列表复选框保持 disabled；
 * 3. 剥离非安全协议链接，所有安全链接设为 target="_blank" 与 rel="noopener noreferrer"；
 * 4. 移除所有内联样式与自定义属性（包括 data-*），仅保留 language-* 类名；
 * 5. 正文文本节点自动在中西文之间补薄空格，代码与预格式化块内保持原样；
 * 6. 通过 DOMPurify 严格白名单过滤。
 */
/**
 * Markdown 库按需加载（#1244）：`marked` 与 `dompurify` 只在真的要渲染 Markdown 时才下载，
 * 不进首屏那一批 chunk。加载一次就复用同一个 Promise。
 */
export interface MarkdownLibs {
  marked: { parse(src: string, opts: Record<string, unknown>): string | Promise<string> };
  dompurify: { sanitize(dirty: string, opts: Record<string, unknown>): string };
}

let libsPromise: Promise<MarkdownLibs> | null = null;
let libsLoaded: MarkdownLibs | null = null;

export function loadMarkdownLibs(): Promise<MarkdownLibs> {
  libsPromise ??= Promise.all([import('marked'), import('dompurify')]).then(([markedMod, purifyMod]) => {
    libsLoaded = { marked: markedMod.marked, dompurify: purifyMod.default };
    return libsLoaded;
  });
  return libsPromise;
}

/** 库已经加载好就直接给出（同步），还没到返回 null：渲染时已到的库同步排版，不先出空的正文 */
export function loadedMarkdownLibs(): MarkdownLibs | null {
  return libsLoaded;
}

/** 测试和调用方用：把已加载好的库塞进来，或清掉等下次重新加载 */
export function setMarkdownLibsForTesting(libs: MarkdownLibs | null): void {
  libsLoaded = libs;
  libsPromise = libs === null ? null : Promise.resolve(libs);
}

export function safeMarkdown(raw: string, libs: MarkdownLibs): string {
  if (typeof document === 'undefined') {
    return raw;
  }
  const holder = document.createElement('template');
  holder.innerHTML = raw;
  const root = holder.content;
  const doc = root.ownerDocument || document;

  // 1. 图片转为普通链接（新窗口打开，无远程网络请求）
  const imgs = Array.from(root.querySelectorAll('img'));
  for (const img of imgs) {
    const src = img.getAttribute('src') || '';
    const alt = img.getAttribute('alt');
    const label = alt && alt.length > 0 ? alt : src;
    if (img.closest('a')) {
      img.replaceWith(doc.createTextNode(label));
      continue;
    }
    const link = doc.createElement('a');
    if (safeHref(src)) {
      link.setAttribute('href', src);
    }
    link.textContent = label;
    link.setAttribute('target', '_blank');
    link.setAttribute('rel', 'noopener noreferrer');
    img.replaceWith(link);
  }

  // 2. 表单与非复选框输入控件均被过滤，任务清单复选框强制 disabled
  const inputs = Array.from(root.querySelectorAll('input'));
  for (const input of inputs) {
    if ((input.getAttribute('type') || '').toLowerCase() === 'checkbox') {
      input.setAttribute('type', 'checkbox');
      input.setAttribute('disabled', '');
    } else {
      input.remove();
    }
  }

  const badElements = Array.from(root.querySelectorAll('form, button, textarea, select, style'));
  for (const el of badElements) {
    el.remove();
  }

  // 3. 链接只允许安全网络链接与锚点，其余去掉 href；链接新窗口打开
  const links = Array.from(root.querySelectorAll('a'));
  for (const a of links) {
    const href = a.getAttribute('href');
    if (!safeHref(href)) {
      a.removeAttribute('href');
    }
    a.setAttribute('target', '_blank');
    a.setAttribute('rel', 'noopener noreferrer');
  }

  // 4. class 只保留 language-*，其他 class 剥离
  const elementsWithClass = Array.from(root.querySelectorAll('[class]'));
  for (const el of elementsWithClass) {
    const keep: string[] = [];
    for (let i = 0; i < el.classList.length; i++) {
      const cls = el.classList.item(i);
      if (cls && cls.startsWith('language-')) {
        keep.push(cls);
      }
    }
    if (keep.length > 0) {
      el.setAttribute('class', keep.join(' '));
    } else {
      el.removeAttribute('class');
    }
  }

  // 5. 中英文间距只作用于非代码文本节点
  const walker = doc.createTreeWalker(root, NodeFilter.SHOW_TEXT);
  let currentNode = walker.nextNode();
  while (currentNode) {
    const parent = currentNode.parentElement;
    if (!parent?.closest('code, pre') && currentNode.nodeValue) {
      currentNode.nodeValue = spaceText(currentNode.nodeValue);
    }
    currentNode = walker.nextNode();
  }

  return libs.dompurify.sanitize(holder.innerHTML, {
    ALLOWED_TAGS: [...MD_TAGS],
    ALLOWED_ATTR: [...MD_ATTRS],
    ALLOW_DATA_ATTR: false,
  });
}

/**
 * 完整解析 Markdown 文本并返回清洗后的 HTML 字符串（库已加载时用这个同步版本）
 */
export function renderMarkdownSync(text: string | null | undefined, libs: MarkdownLibs): string {
  if (text == null || text === '') {
    return '';
  }
  try {
    const preprocessed = cjkDelimiterText(String(text));
    const parsed = libs.marked.parse(preprocessed, { gfm: true, breaks: true });
    if (typeof parsed === 'string') {
      return safeMarkdown(parsed, libs);
    }
  } catch {
    // 降级使用预格式化纯文本
  }
  return `<pre class="screen">${escapeHtml(String(text))}</pre>`;
}

/** 完整解析 Markdown 文本并返回清洗后的 HTML 字符串（按需加载库） */
export async function renderMarkdown(text: string | null | undefined): Promise<string> {
  if (text == null || text === '') {
    return '';
  }
  return renderMarkdownSync(text, await loadMarkdownLibs());
}

/**
 * 挂载为旧版全局 markdown() 函数，方便 drive 测试复用
 */
declare global {
  interface Window {
    markdown?: (text: string) => string;
  }
}

if (typeof window !== 'undefined') {
  // 库是异步加载的，这里先同步给出纯文本（调用的地方只用来在测试里看一眼原文）
  window.markdown = (text: string): string => `<div class="md">${escapeHtml(String(text))}</div>`;
}
