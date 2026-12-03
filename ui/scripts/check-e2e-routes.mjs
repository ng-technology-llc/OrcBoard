#!/usr/bin/env node
/**
 * 手写路由的闸（#1916，U·四·S2）：e2e 用例和帮手里 `.route(` 指向 /api/、又自己回假数据的，
 * 绕过了假后台（mockBoard、mockEndpoint）的契约校验，一律报出来。
 *
 * - 扫 ui/e2e 和 ui/src 下的 .ts/.tsx/.mts/.mjs/.js（按文件系统扫，没提交的新文件也算）。
 * - 命中：第一个参数（地址写法）字面里有 /api，并且处理函数里调了 fulfill，或者既不 abort、
 *   也不 continue/fallback（交给别的帮手去回数据）。只 abort() 模拟断线、只 continue/fallback 的不算。
 * - 地址或处理函数写成常量、函数名的，顺着定义去看（同文件，或相对路径 import 的那一层）；
 *   还认不出的名字（帮手的形参）按可能指向 /api/ 算。
 * - 现有命中按文件登记在 ui/e2e/route-baseline.txt（`<文件> | <条数>`）。
 *   基线只许减不许加：基线外的文件、条数比基线多，都失败；改掉命中后条数比基线少，也失败，提示把基线减下来。
 *
 * 用法：node ui/scripts/check-e2e-routes.mjs（从仓库根或 ui/ 跑都一样）
 *       node ui/scripts/check-e2e-routes.mjs --print   列出当前全部命中（重写基线时用）
 */
import { readFileSync, readdirSync, existsSync } from 'node:fs';
import { dirname, join, relative, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';

const UI_DIR = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const REPO_ROOT = resolve(UI_DIR, '..');
const BASELINE = join(UI_DIR, 'e2e', 'route-baseline.txt');
const SCAN_DIRS = ['e2e', 'src'].map((d) => join(UI_DIR, d));
const EXTS = /\.(ts|tsx|mts|mjs|js)$/;
const SKIP_DIRS = new Set(['node_modules', 'dist', '.reports', 'test-results', 'playwright-report']);

function listFiles(dir, out = []) {
  if (!existsSync(dir)) return out;
  for (const ent of readdirSync(dir, { withFileTypes: true })) {
    if (ent.isDirectory()) {
      if (!SKIP_DIRS.has(ent.name)) listFiles(join(dir, ent.name), out);
    } else if (EXTS.test(ent.name)) {
      out.push(join(dir, ent.name));
    }
  }
  return out;
}

const REGEX_PREV = new Set(['', '(', ',', '=', ':', '[', '!', '&', '|', '?', '{', '}', ';', '>', '+', '-', '*', '%', '~', '^', '<']);

/**
 * 从 start（一个开括号）往后找到配对的闭括号，跳过字符串、模板、正则字面量和注释。
 * 返回闭括号的下标；找不到返回 -1。
 */
function matchClose(text, start) {
  const stack = [];
  let prev = '';
  for (let i = start; i < text.length; i++) {
    const c = text[i];
    const next = text[i + 1];
    if (c === '/' && next === '/') {
      const nl = text.indexOf('\n', i);
      i = nl === -1 ? text.length : nl;
      continue;
    }
    if (c === '/' && next === '*') {
      const end = text.indexOf('*/', i + 2);
      i = end === -1 ? text.length : end + 1;
      continue;
    }
    if (c === '"' || c === "'") {
      i = skipString(text, i, c);
      prev = 'a';
      continue;
    }
    if (c === '`') {
      i = skipTemplate(text, i);
      prev = 'a';
      continue;
    }
    if (c === '/' && REGEX_PREV.has(prev)) {
      i = skipRegex(text, i);
      prev = 'a';
      continue;
    }
    if (c === '(' || c === '[' || c === '{') stack.push(c);
    else if (c === ')' || c === ']' || c === '}') {
      stack.pop();
      if (stack.length === 0) return i;
    }
    if (!/\s/.test(c)) prev = /[A-Za-z0-9_$)\].]/.test(c) ? 'a' : c;
  }
  return -1;
}

function skipString(text, i, quote) {
  for (let j = i + 1; j < text.length; j++) {
    if (text[j] === '\\') j++;
    else if (text[j] === quote || text[j] === '\n') return j;
  }
  return text.length;
}

function skipTemplate(text, i) {
  for (let j = i + 1; j < text.length; j++) {
    if (text[j] === '\\') j++;
    else if (text[j] === '`') return j;
    else if (text[j] === '$' && text[j + 1] === '{') {
      const end = matchClose(text, j + 1);
      if (end === -1) return text.length;
      j = end;
    }
  }
  return text.length;
}

function skipRegex(text, i) {
  let inClass = false;
  for (let j = i + 1; j < text.length; j++) {
    const c = text[j];
    if (c === '\\') j++;
    else if (c === '\n') return j;
    else if (inClass) {
      if (c === ']') inClass = false;
    } else if (c === '[') inClass = true;
    else if (c === '/') {
      while (/[a-z]/.test(text[j + 1] ?? '')) j++;
      return j;
    }
  }
  return text.length;
}

/** 把括号里的实参按顶层逗号切开 */
function splitArgs(inner) {
  const args = [];
  let depth = 0;
  let cur = '';
  let prev = '';
  for (let i = 0; i < inner.length; i++) {
    const c = inner[i];
    if (c === '"' || c === "'" || c === '`' || (c === '/' && REGEX_PREV.has(prev) && inner[i + 1] !== '/' && inner[i + 1] !== '*')) {
      const end = c === '`' ? skipTemplate(inner, i) : c === '/' ? skipRegex(inner, i) : skipString(inner, i, c);
      cur += inner.slice(i, end + 1);
      i = end;
      prev = 'a';
      continue;
    }
    if (c === '/' && (inner[i + 1] === '/' || inner[i + 1] === '*')) {
      const end = inner[i + 1] === '/' ? inner.indexOf('\n', i) : inner.indexOf('*/', i) + 1;
      i = end <= 0 ? inner.length : end;
      continue;
    }
    if (c === '(' || c === '[' || c === '{') depth++;
    else if (c === ')' || c === ']' || c === '}') depth--;
    if (c === ',' && depth === 0) {
      args.push(cur.trim());
      cur = '';
    } else cur += c;
    if (!/\s/.test(c)) prev = /[A-Za-z0-9_$)\].]/.test(c) ? 'a' : c;
  }
  if (cur.trim()) args.push(cur.trim());
  return args;
}

/** 相对路径导入的模块文件（试常见扩展名）；找不到返回 null */
function importedFile(file, spec) {
  if (!spec.startsWith('.')) return null;
  const base = resolve(dirname(file), spec);
  for (const cand of [base, ...['.ts', '.tsx', '.mts', '.mjs', '.js'].map((e) => base + e), join(base, 'index.ts')]) {
    if (EXTS.test(cand) && existsSync(cand)) return cand;
  }
  return null;
}

/** 这个名字从哪个相对路径导入（import { X } / import { Y as X }） */
function importSource(text, name) {
  const re = /import\s*(?:type\s*)?\{([^}]*)\}\s*from\s*['"]([^'"]+)['"]/g;
  let m;
  while ((m = re.exec(text))) {
    for (const part of (m[1] ?? '').split(',')) {
      const [orig = '', alias] = part.trim().replace(/^type\s+/, '').split(/\s+as\s+/);
      if ((alias ?? orig).trim() === name) return { spec: m[2] ?? '', orig: orig.trim() };
    }
  }
  return null;
}

/**
 * 常量、函数名换成定义文字：先找同文件，再顺着相对路径的 import 找一层（如 detail.support.ts 的 PEEK_URL）。
 * 找不到返回原样。
 */
function resolveIdent(text, arg, file) {
  if (!/^[A-Za-z_$][\w$]*$/.test(arg)) return arg;
  const local = defText(text, arg);
  if (local !== null || !file) return local ?? arg;
  const src = importSource(text, arg);
  const target = src && importedFile(file, src.spec);
  if (!src || !target) return arg;
  return defText(readFileSync(target, 'utf8'), src.orig) ?? arg;
}

function defText(text, arg) {
  const decl = new RegExp(`(?:const|let|var)\\s+${arg}\\b[^=]*=|function\\s+${arg}\\s*\\(`).exec(text);
  if (!decl) return null;
  const from = decl.index + decl[0].length;
  if (decl[0].startsWith('function')) {
    const paramsEnd = matchClose(text, from - 1);
    const bodyStart = paramsEnd === -1 ? -1 : text.indexOf('{', paramsEnd);
    const bodyEnd = bodyStart === -1 ? -1 : matchClose(text, bodyStart);
    return bodyEnd === -1 ? null : text.slice(decl.index, bodyEnd + 1);
  }
  // const x = …：取到这一层的分号或换行（括号里的换行不算）
  let depth = 0;
  for (let i = from; i < text.length; i++) {
    const c = text[i];
    if (c === '"' || c === "'") i = skipString(text, i, c);
    else if (c === '`') i = skipTemplate(text, i);
    else if (c === '(' || c === '[' || c === '{') depth++;
    else if (c === ')' || c === ']' || c === '}') depth--;
    else if ((c === ';' || c === '\n') && depth <= 0) return text.slice(from, i);
  }
  return text.slice(from);
}

const API_TARGET = /(\/|\\\/)api(\b|\/|\\\/)/;

function isHit(text, args, file) {
  const [target = '', handler = ''] = args;
  const where = resolveIdent(text, target, file);
  // 认不出的名字（帮手的形参，如 fulfillRecorded 的 glob）按可能指向 /api/ 算：宁可多登记一行基线，不漏
  const unknown = where === target && /^[A-Za-z_$][\w$]*$/.test(target);
  if (!unknown && !API_TARGET.test(where)) return false;
  const body = resolveIdent(text, handler, file);
  if (/\.fulfill\s*\(/.test(body)) return true;
  // 不回假数据的：只 abort（模拟断线）、continue（放给真网络）、fallback（交给更早的路由）
  return !/\.(abort|continue|fallback)\s*\(/.test(body);
}

function lineOf(text, index) {
  return text.slice(0, index).split('\n').length;
}

/** 扫一个文件，返回命中的行号 */
export function scanText(text, file) {
  const hits = [];
  const re = /\.route\s*\(/g;
  let m;
  while ((m = re.exec(text))) {
    const open = m.index + m[0].length - 1;
    const close = matchClose(text, open);
    if (close === -1) continue;
    const args = splitArgs(text.slice(open + 1, close));
    if (isHit(text, args, file)) hits.push(lineOf(text, m.index));
  }
  return hits;
}

function rel(file) {
  return relative(REPO_ROOT, file).split(sep).join('/');
}

function scanAll() {
  const found = new Map();
  for (const dir of SCAN_DIRS) {
    for (const file of listFiles(dir)) {
      const lines = scanText(readFileSync(file, 'utf8'), file);
      if (lines.length > 0) found.set(rel(file), lines);
    }
  }
  return found;
}

function readBaseline() {
  const map = new Map();
  if (!existsSync(BASELINE)) return map;
  const lines = readFileSync(BASELINE, 'utf8').split('\n');
  lines.forEach((raw, i) => {
    const line = raw.trim();
    if (!line || line.startsWith('#')) return;
    const [file = '', count = ''] = line.split('|').map((p) => p.trim());
    if (!file || !/^\d+$/.test(count)) {
      throw new Error(`ui/e2e/route-baseline.txt 第 ${i + 1} 行格式不对（应为「<文件> | <条数>」）：${line}`);
    }
    if (map.has(file)) throw new Error(`ui/e2e/route-baseline.txt 里 ${file} 登记了不止一次`);
    map.set(file, Number(count));
  });
  return map;
}

function main() {
  const found = scanAll();
  if (process.argv.includes('--print')) {
    for (const [file, lines] of [...found].sort()) console.log(`${file} | ${lines.length}`);
    return 0;
  }
  const baseline = readBaseline();
  const problems = [];
  for (const [file, lines] of [...found].sort()) {
    const allowed = baseline.get(file) ?? 0;
    if (lines.length > allowed) {
      const where = lines.map((l) => `${file}:${l}`).join('、');
      problems.push(
        allowed === 0
          ? `${file}：手写了 ${lines.length} 条指向 /api/ 的假接口（${where}），基线外不许新加；改用 mockBoard / mockEndpoint`
          : `${file}：手写的 /api/ 假接口 ${lines.length} 条，比基线的 ${allowed} 条多（${where}）；改用 mockBoard / mockEndpoint`,
      );
    }
  }
  for (const [file, allowed] of [...baseline].sort()) {
    const now = found.get(file)?.length ?? 0;
    if (now < allowed) {
      problems.push(`${file}：手写的 /api/ 假接口剩 ${now} 条，基线写的是 ${allowed} 条；把 ui/e2e/route-baseline.txt 这一行${now === 0 ? '删掉' : `改成 ${now}`}（基线只许减）`);
    }
  }
  if (problems.length > 0) {
    console.error(`check-e2e-routes：${problems.length} 处不合\n${problems.map((p) => `- ${p}`).join('\n')}`);
    return 1;
  }
  const total = [...found.values()].reduce((n, l) => n + l.length, 0);
  console.log(`check-e2e-routes：通过（基线内 ${found.size} 个文件、${total} 条手写 /api/ 假接口）`);
  return 0;
}

if (process.argv[1] && resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  process.exitCode = main();
}
