/**
 * 全站六档宽度断点与视口判定
 *
 * 规范：照 S04 验收标准：
 * - < 768: phone（无左栏，顶栏 + 底部导航，单栏页边 16）
 * - 768–1023: tablet（无左栏，顶栏 + 底部导航，单栏最宽 760 居中）
 * - 1024–1279: desktop（侧栏卡 264，一栏最宽 760）
 * - 1280–1919: wide（侧栏卡 264，主栏 640–760 + 次栏 340–480，栏距 24）
 * - 1920–2879: ultrawide（侧栏卡 264，主栏 + 两个次栏 360–480，栏距 32）
 * - >= 2880: massive（侧栏卡 264，四栏）
 * 侧栏卡宽度不随屏宽变（#1633，样稿 A）
 *
 * 不变式：画面不直接读 breakpoints.ts 常量，只经 useWidth()。
 * 除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import { useState, useEffect } from 'react';

export type BreakpointTier =
  | 'phone'
  | 'tablet'
  | 'desktop'
  | 'wide'
  | 'ultrawide'
  | 'massive';

export const BREAKPOINT_PHONE_MAX = 767;
export const BREAKPOINT_TABLET_MAX = 1023;
export const BREAKPOINT_DESKTOP_MAX = 1279;
export const BREAKPOINT_WIDE_MAX = 1919;
export const BREAKPOINT_ULTRAWIDE_MAX = 2879;

export function getBreakpointTier(width: number): BreakpointTier {
  if (width < 768) return 'phone';
  if (width < 1024) return 'tablet';
  if (width < 1280) return 'desktop';
  if (width < 1920) return 'wide';
  if (width < 2880) return 'ultrawide';
  return 'massive';
}

export function getRailWidth(width: number): number {
  if (width < 1024) return 0;
  return 264;
}

export function getColumnCount(width: number): number {
  if (width < 1280) return 1;
  if (width < 1920) return 2;
  if (width < 2880) return 3;
  return 4;
}

export interface WidthState {
  width: number;
  tier: BreakpointTier;
  hasRail: boolean;
  railWidth: number;
  columns: number;
  isMobile: boolean;
  isNarrow: boolean;
}

function computeWidthState(width: number): WidthState {
  const tier = getBreakpointTier(width);
  const railWidth = getRailWidth(width);
  const columns = getColumnCount(width);
  return {
    width,
    tier,
    hasRail: railWidth > 0,
    railWidth,
    columns,
    isMobile: width < 768,
    isNarrow: width < 1024,
  };
}

function getInitialWidth(): number {
  if (typeof window !== 'undefined' && typeof window.innerWidth === 'number') {
    return window.innerWidth;
  }
  return 1440;
}

/**
 * 画面读取宽度的唯一入口 Hook
 */
export function useWidth(): WidthState {
  const [state, setState] = useState<WidthState>(() =>
    computeWidthState(getInitialWidth()),
  );

  useEffect(() => {
    if (typeof window === 'undefined') return;

    function handleResize() {
      const currentWidth = window.innerWidth;
      setState((prev) => {
        if (prev.width === currentWidth) return prev;
        return computeWidthState(currentWidth);
      });
    }

    handleResize();
    window.addEventListener('resize', handleResize);
    return () => {
      window.removeEventListener('resize', handleResize);
    };
  }, []);

  return state;
}

export default useWidth;
