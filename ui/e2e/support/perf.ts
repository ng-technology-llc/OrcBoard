import type { Page } from '@playwright/test';

export interface MutationCounts {
  readonly addedNodes: number;
  readonly removedNodes: number;
  readonly textChanges: number;
  readonly recordsCount: number;
}

export interface MutationCounter {
  getCounts(): Promise<MutationCounts>;
  reset(): Promise<void>;
  detach(): Promise<void>;
}

export interface FirstScreenMetrics {
  readonly domContentLoaded: number;
  readonly load: number;
  readonly firstContentfulPaint: number | null;
  readonly navigationDuration: number;
}

export interface TypingLatencyResult {
  readonly samples: readonly number[];
  readonly p50: number;
  readonly p90: number;
  readonly max: number;
  readonly mean: number;
}

declare global {
  interface Window {
    __perfMutationObserver?: MutationObserver;
    __perfMutationCounts?: {
      addedNodes: number;
      removedNodes: number;
      textChanges: number;
      recordsCount: number;
    };
    __typingLatencies?: number[];
    __typingCleanup?: () => void;
  }
}

/**
 * 在目标节点上挂载 MutationObserver 监视 DOM 节点变动（用于 G1/G2 门槛断言）
 * @param page Playwright 页面实例
 * @param targetSelector 监视的目标元素选择器，默认 body
 */
export async function attachMutationCounter(
  page: Page,
  targetSelector: string = 'body'
): Promise<MutationCounter> {
  await page.evaluate((selector) => {
    const target = document.querySelector(selector);
    if (!target) {
      throw new Error(`attachMutationCounter 未找到目标元素: ${selector}`);
    }

    const counts = {
      addedNodes: 0,
      removedNodes: 0,
      textChanges: 0,
      recordsCount: 0,
    };

    const observer = new MutationObserver((mutations) => {
      counts.recordsCount += mutations.length;
      for (const m of mutations) {
        for (let i = 0; i < m.addedNodes.length; i++) {
          const node = m.addedNodes[i];
          if (node && node.nodeType === 1) {
            counts.addedNodes += 1;
          }
        }
        for (let i = 0; i < m.removedNodes.length; i++) {
          const node = m.removedNodes[i];
          if (node && node.nodeType === 1) {
            counts.removedNodes += 1;
          }
        }
        if (m.type === 'characterData') {
          counts.textChanges += 1;
        }
      }
    });

    observer.observe(target, {
      childList: true,
      subtree: true,
      characterData: true,
    });

    window.__perfMutationObserver = observer;
    window.__perfMutationCounts = counts;
  }, targetSelector);

  return {
    async getCounts(): Promise<MutationCounts> {
      return await page.evaluate(() => {
        return (
          window.__perfMutationCounts || {
            addedNodes: 0,
            removedNodes: 0,
            textChanges: 0,
            recordsCount: 0,
          }
        );
      });
    },

    async reset(): Promise<void> {
      await page.evaluate(() => {
        if (window.__perfMutationCounts) {
          window.__perfMutationCounts.addedNodes = 0;
          window.__perfMutationCounts.removedNodes = 0;
          window.__perfMutationCounts.textChanges = 0;
          window.__perfMutationCounts.recordsCount = 0;
        }
      });
    },

    async detach(): Promise<void> {
      await page.evaluate(() => {
        if (window.__perfMutationObserver) {
          window.__perfMutationObserver.disconnect();
          delete window.__perfMutationObserver;
          delete window.__perfMutationCounts;
        }
      });
    },
  };
}

/**
 * 测量特定操作期间发生的 DOM 变动计数
 */
export async function countMutationsDuring<T>(
  page: Page,
  action: () => Promise<T>,
  targetSelector: string = 'body'
): Promise<{ result: T; counts: MutationCounts }> {
  const counter = await attachMutationCounter(page, targetSelector);
  try {
    const result = await action();
    const counts = await counter.getCounts();
    return { result, counts };
  } finally {
    await counter.detach();
  }
}

/**
 * 测量首屏耗时指标
 */
export async function measureFirstScreen(page: Page): Promise<FirstScreenMetrics> {
  return await page.evaluate(() => {
    const navEntries = performance.getEntriesByType('navigation');
    const firstNav = navEntries[0];
    const paintEntries = performance.getEntriesByName('first-contentful-paint');
    const firstPaint = paintEntries[0];
    const fcp = firstPaint ? firstPaint.startTime : null;

    let domContentLoaded = 0;
    let load = 0;
    let navigationDuration = 0;

    if (firstNav && 'domContentLoadedEventEnd' in firstNav && 'loadEventEnd' in firstNav) {
      const navTiming = firstNav;
      domContentLoaded = navTiming.domContentLoadedEventEnd - navTiming.startTime;
      load = navTiming.loadEventEnd - navTiming.startTime;
      navigationDuration = navTiming.duration;
    }

    return {
      domContentLoaded,
      load,
      firstContentfulPaint: fcp,
      navigationDuration,
    };
  });
}

/**
 * 测量打字延迟
 * 在目标输入框中连续输入字符，测量从按键输入到下一帧渲染的延迟统计
 */
export async function measureTypingLatency(
  page: Page,
  inputSelector: string,
  text: string = '这是一段打字延迟基准测试文本'
): Promise<TypingLatencyResult> {
  await page.focus(inputSelector);

  // 在页面中安装输入延迟捕获器
  await page.evaluate((selector) => {
    const el = document.querySelector(selector);
    if (!el) throw new Error(`找不到输入框: ${selector}`);

    const latencies: number[] = [];
    window.__typingLatencies = latencies;

    let keydownTime = 0;
    const onKeydown = () => {
      keydownTime = performance.now();
    };

    const onInput = () => {
      const start = keydownTime || performance.now();
      requestAnimationFrame(() => {
        const end = performance.now();
        latencies.push(end - start);
      });
    };

    el.addEventListener('keydown', onKeydown);
    el.addEventListener('input', onInput);

    window.__typingCleanup = () => {
      el.removeEventListener('keydown', onKeydown);
      el.removeEventListener('input', onInput);
    };
  }, inputSelector);

  for (const char of text) {
    await page.keyboard.press(char);
    // 等待微任务与渲染周期
    await page.evaluate(() => new Promise((resolve) => requestAnimationFrame(resolve)));
  }

  const samples = await page.evaluate(() => {
    if (window.__typingCleanup) window.__typingCleanup();
    return window.__typingLatencies || [];
  });

  if (samples.length === 0) {
    return {
      samples: [],
      p50: 0,
      p90: 0,
      max: 0,
      mean: 0,
    };
  }

  const sorted = [...samples].sort((a, b) => a - b);
  const p50 = sorted[Math.floor(sorted.length * 0.5)] || 0;
  const p90 = sorted[Math.floor(sorted.length * 0.9)] || 0;
  const max = sorted[sorted.length - 1] || 0;
  const sum = sorted.reduce((acc, cur) => acc + cur, 0);
  const mean = sum / sorted.length;

  return {
    samples: sorted,
    p50,
    p90,
    max,
    mean,
  };
}
