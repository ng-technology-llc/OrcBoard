/**
 * 宽度档位与响应式读取 Hook
 *
 * 规范：按 S12 验收标准：
 * - 画面仅通过 useWidth() 读取当前断点档位与视口信息，不直接引用 breakpoints.ts 常量。
 * - 六档宽度：phone (<768)、tablet (768–1023)、desktop (1024–1279)、
 *   wide (1280–1919)、ultrawide (1920–2879)、massive (>=2880)。
 *
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。部件不引用画面。
 */

import { useState, useEffect } from 'react';
import {
  getBreakpointTier,
  getRailWidth,
  getColumnCount,
  type BreakpointTier,
  type WidthState,
} from './breakpoints';

export type { BreakpointTier, WidthState };

/**
 * 根据给定的宽度数值纯函数计算 WidthState
 */
export function computeWidthState(width: number): WidthState {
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
 * 画面读取宽度的入口 Hook
 * 监听 window 的 resize 事件并自动返回当前视口状态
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
