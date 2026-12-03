import type { Page } from '@playwright/test';
import { TONE_MARKS } from '../../src/model/status';
import { waitLayoutSettled } from './viewports';
import { strictForCurrentTest } from './strict-state';
import { probeLayout } from './layout-probe';
import type { LayoutProbeResult } from './layout-probe-types';

export type { LayoutProbeResult };

/**
 * 严格模式开关：默认开，只有显式 E2E_STRICT=0 或当前用例文件登记在 ui/e2e/strict-baseline.txt
 * 里才关。开着时新生效的版式检查（状态词记号按真实输出认、对比度必须量到元素）才会报错；
 * 关着时版式检查和以前一样。#1088 的假数据检查用同一个开关名。
 */
export function isStrict(): boolean {
  return strictForCurrentTest();
}

export interface LayoutContext {
  screenId?: string;
  width?: number;
  theme?: string;
  /** 不给就看当前用例文件（基线里的照旧宽松，其余默认严格）；支架自身用例用它固定开或关 */
  strict?: boolean;
}

const toneMarks: Record<string, string> = Object.fromEntries(Object.entries(TONE_MARKS));

/**
 * 在页面内执行探针，返回版式九项度量数据
 */
export async function measureLayout(
  page: Page,
  strict: boolean = isStrict(),
): Promise<LayoutProbeResult> {
  await waitLayoutSettled(page);
  return page.evaluate(probeLayout, { strict, toneMarks });
}

/**
 * 断言版式九项全部达标
 */
export async function assertLayout(
  page: Page,
  context?: LayoutContext,
): Promise<LayoutProbeResult> {
  const strict = context?.strict ?? isStrict();
  const m = await measureLayout(page, strict);
  const tag = `[${context?.screenId || 'screen'}] (${context?.width || m.w}px, ${context?.theme || 'light'})`;

  if (m.hscroll) {
    throw new Error(`版式扫描失败 ${tag}: 页面产生非预期的横向滚动`);
  }
  if (m.spillN > 0) {
    throw new Error(
      `版式扫描失败 ${tag}: 元素冲出视口(${m.spillN}处): ${m.spill.join(', ')}`,
    );
  }
  if (m.textOverlapN > 0) {
    throw new Error(
      `版式扫描失败 ${tag}: 存在叠字异常(${m.textOverlapN}处): ${m.textOverlap.join(', ')}`,
    );
  }
  if (m.minFs < 14.5) {
    throw new Error(
      `版式扫描失败 ${tag}: 最小字号小于 15px (${m.minFs}px 在 ${m.minFsEl})`,
    );
  }
  if (m.maxChars > 40.5) {
    throw new Error(
      `版式扫描失败 ${tag}: 单行字符数超过 40 字 (${m.maxChars}字 在 ${m.maxCharsEl})`,
    );
  }
  if (m.smallTapsN > 0 && m.taps > 0) {
    throw new Error(
      `版式扫描失败 ${tag}: 可点击控件热区小于 44×44 (${m.smallTapsN}处): ${m.smallTaps.join(', ')}`,
    );
  }
  if (m.tapOverlapN > 0) {
    throw new Error(
      `版式扫描失败 ${tag}: 可点击控件互有重叠(${m.tapOverlapN}处): ${m.tapOverlaps.join(', ')}`,
    );
  }
  if (m.minContrast < 4.5 && m.minContrastEl) {
    throw new Error(
      `版式扫描失败 ${tag}: 文本对比度低于 4.5:1 (${m.minContrast} 在 ${m.minContrastEl})`,
    );
  }
  if (strict && m.contrastN === 0) {
    throw new Error(
      `版式扫描失败 ${tag}: 对比度检查没有量到任何元素（量到 0 个，检查等于没做）`,
    );
  }
  if (m.mkBadN > 0) {
    throw new Error(
      `版式扫描失败 ${tag}: 状态词缺少匹配的记号(${m.mkBadN}处): ${m.mkBad.join(', ')}`,
    );
  }

  return m;
}
