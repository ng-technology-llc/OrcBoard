import { existsSync, readFileSync } from 'node:fs';
import { join, relative, resolve, sep } from 'node:path';
import { expect, test } from '@playwright/test';
import type { Page } from '@playwright/test';
import { REPO_ROOT, strictEnabled } from './contract-ajv';
import type { StrictKind } from './contract-ajv';

export interface StrictViolation {
  kind: StrictKind;
  detail: string;
}

interface StrictState {
  violations: StrictViolation[];
  endpoints: RegExp[];
  guarded: boolean;
}

const strictStates = new WeakMap<Page, StrictState>();

export function strictState(page: Page): StrictState {
  let st = strictStates.get(page);
  if (!st) {
    st = { violations: [], endpoints: [], guarded: false };
    strictStates.set(page, st);
  }
  return st;
}

/** 当前页面在严格模式下已记下的违规（不清空） */
export function getStrictViolations(page: Page): StrictViolation[] {
  return [...strictState(page).violations];
}

/** 取走并清空违规；支架自测证明「会失败」之后用它把记录清掉，免得用例结束时再失败一次 */
export function takeStrictViolations(page: Page): StrictViolation[] {
  const st = strictState(page);
  const taken = st.violations;
  st.violations = [];
  return taken;
}

export const STRICT_BASELINE_PATH = join(REPO_ROOT, 'ui/e2e/strict-baseline.txt');

export interface StrictBaselineEntry {
  file: string;
  ticket: string;
  reason: string;
}

/**
 * 解析严格模式基线：每行 `<文件> | 清零：<单号> | <理由>`，`#` 开头的行是注释，空行忽略（同 tools/layers_baseline.txt）。
 * 格式不对就抛错：基线写坏了会让本该严格的用例悄悄变宽松，宁可当场失败。
 */
export function parseStrictBaseline(text: string): StrictBaselineEntry[] {
  const entries: StrictBaselineEntry[] = [];
  const lines = text.split('\n');
  for (let i = 0; i < lines.length; i++) {
    const line = (lines[i] ?? '').trim();
    if (!line || line.startsWith('#')) continue;
    const parts = line.split('|').map((p) => p.trim());
    const [file = '', ticketPart = '', reason = ''] = parts;
    const ticket = ticketPart.replace(/^清零：/, '');
    if (parts.length < 3 || !file || !ticketPart.startsWith('清零：') || !ticket || !reason) {
      throw new Error(
        `ui/e2e/strict-baseline.txt 第 ${i + 1} 行格式不对（应为「<文件> | 清零：<单号> | <理由>」）：${line}`,
      );
    }
    entries.push({ file, ticket, reason });
  }
  return entries;
}

/** 基线文件路径换成仓库相对路径，好和基线里的写法对上（Windows 的分隔符也换成 /） */
export function baselineKey(file: string): string {
  return relative(REPO_ROOT, resolve(file)).split(sep).join('/');
}

let baselineCache: Map<string, StrictBaselineEntry> | undefined;

/** 读基线（进程内只读一次）；文件不存在就是空基线，等于全部严格 */
export function strictBaseline(path: string = STRICT_BASELINE_PATH): Map<string, StrictBaselineEntry> {
  if (baselineCache) return baselineCache;
  if (!existsSync(path)) return new Map();
  const cache = new Map<string, StrictBaselineEntry>();
  for (const entry of parseStrictBaseline(readFileSync(path, 'utf8'))) {
    if (cache.has(entry.file)) {
      throw new Error(`ui/e2e/strict-baseline.txt 里 ${entry.file} 登记了不止一次`);
    }
    cache.set(entry.file, entry);
  }
  baselineCache = cache;
  return cache;
}

/** 这个用例文件是不是登记在基线里（基线里的照旧宽松，其余一律严格） */
export function isInStrictBaseline(file: string): boolean {
  return strictBaseline().has(baselineKey(file));
}

/**
 * 给定用例文件，判断这次用不用严格模式：只有显式 E2E_STRICT=0 或文件在基线里才不用。
 * 拿不到文件名（不在用例里调用）时按严格算。
 */
export function strictForFile(file?: string): boolean {
  if (!strictEnabled()) return false;
  if (!file) return true;
  return !isInStrictBaseline(file);
}

/** 当前用例文件用不用严格模式；不在 Playwright 用例里（比如被产品代码引用）时按严格算 */
export function strictForCurrentTest(): boolean {
  let file = '';
  try {
    file = test.info().file;
  } catch {
    file = '';
  }
  return strictForFile(file);
}

export function formatViolations(list: StrictViolation[]): string {
  return list.map((v) => `[${v.kind}] ${v.detail}`).join('\n');
}

/**
 * 用例结束时的判定：严格模式记下过违规就抛错，用例失败。
 * fixtures.ts 的 strictGuard 夹具与 fixtures.strict.e2e.ts 的自测调的是同一个函数，
 * 所以自测证明的是「用例结束时真的会失败」，不是另写一遍判断。
 */
export function throwIfStrictViolations(page: Page): void {
  const { violations } = strictState(page);
  if (violations.length === 0) return;
  throw new Error(`E2E_STRICT 违规 ${violations.length} 条：\n${formatViolations(violations)}`);
}

/** 这个页面用的 test 有没有装上用例结束时的判定钩子（strictGuard 是 auto 夹具，一律装上） */
export function isStrictGuarded(page: Page): boolean {
  return strictState(page).guarded;
}

/**
 * 记一条违规。用例用的是本文件的 test（带 strictGuard）时，用例结束时统一失败；
 * 用的是 @playwright/test 原版 test 时没有结束钩子，就地用软断言让用例失败。
 */
export function recordViolation(page: Page, v: StrictViolation): void {
  const st = strictState(page);
  // 同一条违规（比如每次轮询 /api/board 都报同一个多余字段）只记一次
  if (st.violations.some((x) => x.kind === v.kind && x.detail === v.detail)) return;
  st.violations.push(v);
  if (st.guarded) return;
  try {
    expect.soft(false, `E2E_STRICT [${v.kind}] ${v.detail}`).toBe(true);
  } catch {
    // 用例已经结束，没有可失败的对象；违规仍在记录里
  }
}

/** Playwright 风格的 URL glob 转正则：** 任意、* 不跨 /、? 单个字符、{a,b} 二选一 */
export function globToRegExp(glob: string): RegExp {
  let re = '';
  let inBrace = false;
  for (let i = 0; i < glob.length; i++) {
    const c = glob[i];
    if (c === '*') {
      if (glob[i + 1] === '*') {
        re += '.*';
        i++;
      } else {
        re += '[^/]*';
      }
    } else if (c === '?') {
      re += '.';
    } else if (c === '{') {
      inBrace = true;
      re += '(?:';
    } else if (c === '}' && inBrace) {
      inBrace = false;
      re += ')';
    } else if (c === ',' && inBrace) {
      re += '|';
    } else if (c !== undefined) {
      re += c.replace(/[.+^$()|\\[\]]/g, '\\$&');
    }
  }
  return new RegExp(`^${re}$`);
}
