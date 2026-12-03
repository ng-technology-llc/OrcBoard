/**
 * 「输入法组字中途，页面发生变化，输入框保持原样」的端到端帮手（#1199，G3）。
 * 给各组件自己的 e2e 用：先把框弄成「写了几行、光标在中间、滚过一点、正在组字」的样子并给节点做记号，
 * 变化发生以后，再核对是不是还是那一个节点、值、选区、滚动位置、焦点都没动。
 * 只做读写和比对，不替页面补焦点、不放松任何一项。
 */

import { expect } from '@playwright/test';
import type { Locator, Page } from '@playwright/test';

/** 草稿：多行、有中文，光标放中间才有意义 */
export const KEEP_DRAFT = ['先看第一行 abc', '第二行：补充一点背景', '第三行 123', '第四行：还有一项安排', '第五行 xyz', '第六行：收尾'].join('\n');

export interface InputState {
  /** 节点上的记号；被重建的新节点没有这个记号 */
  token: string | null;
  focused: boolean;
  value: string;
  selectionStart: number | null;
  selectionEnd: number | null;
  scrollTop: number;
}

/** 等两帧加一个宏任务，让该画的都画完（只用来排空事件环，不拿来当判定依据） */
export async function frames(page: Page): Promise<void> {
  await page.evaluate(
    () =>
      new Promise<void>((resolve) => {
        requestAnimationFrame(() => {
          requestAnimationFrame(() => {
            setTimeout(resolve, 0);
          });
        });
      }),
  );
}

/** 读输入框现在的样子；框不在页面上就由定位器的等待超时报错 */
export async function readInput(field: Locator): Promise<InputState> {
  return field.evaluate((el) => {
    if (!(el instanceof HTMLTextAreaElement || el instanceof HTMLInputElement)) {
      throw new Error('这个元素不是输入框');
    }
    const token: unknown = Reflect.get(el, '__keepToken');
    return {
      token: typeof token === 'string' ? token : null,
      focused: document.activeElement === el,
      value: el.value,
      selectionStart: el.selectionStart,
      selectionEnd: el.selectionEnd,
      scrollTop: el.scrollTop,
    };
  });
}

/**
 * 把框弄成「组字中途」（how：草稿是敲进去的，还是像 #934 的帮手那样赋值加 input 事件）：写多行草稿、光标放中间、滚动一点、聚焦、开始组字（不上屏）。
 * 返回弄好以后的样子（含节点记号），变化之后拿它做对照。
 */
export async function startComposing(
  page: Page,
  field: Locator,
  how: 'typed' | 'assigned' = 'typed',
): Promise<InputState> {
  await expect(field).toBeVisible();
  if (how === 'typed') {
    await field.fill(KEEP_DRAFT);
  } else {
    // #934 的 G3 帮手写草稿的办法：直接给框赋值，再补一个 input 事件
    await field.evaluate((el, draft) => {
      if (!(el instanceof HTMLTextAreaElement || el instanceof HTMLInputElement)) {
        throw new Error('这个元素不是输入框');
      }
      el.focus();
      el.value = draft;
      el.dispatchEvent(new Event('input', { bubbles: true }));
    }, KEEP_DRAFT);
  }
  await field.evaluate((el, draft) => {
    if (!(el instanceof HTMLTextAreaElement || el instanceof HTMLInputElement)) {
      throw new Error('这个元素不是输入框');
    }
    // 框太高放不下草稿时没有滚动位置可比：把高度压矮，让它自己出滚动条
    if (el.scrollHeight <= el.clientHeight + 1) {
      el.style.height = '48px';
      el.style.maxHeight = '48px';
      el.style.overflowY = 'auto';
    }
    Reflect.set(el, '__keepToken', `keep-${Math.random().toString(36).slice(2)}`);
    el.focus();
    const mid = Math.floor(draft.length / 2);
    el.setSelectionRange(mid, mid);
    el.scrollTop = 18;
    el.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }));
    el.dispatchEvent(new CompositionEvent('compositionupdate', { bubbles: true, data: 'nihao' }));
  }, KEEP_DRAFT);
  await frames(page);
  const base = await readInput(field);
  expect(base.token, '做记号失败').not.toBeNull();
  expect(base.value, '组字前框里的草稿不对').toBe(KEEP_DRAFT);
  expect(base.focused, '组字前框没有聚焦').toBe(true);
  expect(base.scrollTop, '框里没有可比的滚动位置').toBeGreaterThan(0);
  return base;
}

/**
 * 变化之后核对：同一个节点（记号还在）、焦点、值、选区、滚动位置都和 base 一样。
 * 排空一次核对一次、再排空一次再核对一次：晚到的重画也要抓到。
 * 框不在页面上（被收起或消失）直接算失败，原因写在报错里。
 */
export async function expectInputKept(page: Page, field: Locator, base: InputState, when: string): Promise<void> {
  await expect(field, `${when}以后输入框不在页面上了`).toHaveCount(1);
  for (let round = 0; round < 2; round += 1) {
    await frames(page);
    const now = await readInput(field);
    expect(now.token, `${when}以后输入框的节点被重建了（记号丢了）`).toBe(base.token);
    expect(now.focused, `${when}以后输入框丢了焦点`).toBe(true);
    expect(now.value, `${when}以后框里的值变了`).toBe(base.value);
    expect([now.selectionStart, now.selectionEnd], `${when}以后光标选区变了`).toEqual([base.selectionStart, base.selectionEnd]);
    expect(now.scrollTop, `${when}以后滚动位置变了`).toBe(base.scrollTop);
  }
}

/**
 * 宽度 1440 → 1279 → 1440：每一步都等到版式真的换了（用 settled 等一个可观察的结果）再核对，
 * 两个方向各核对一次。
 */
export async function expectKeptAcross1280(
  page: Page,
  field: Locator,
  base: InputState,
  layouts: { wide: () => Promise<void>; narrow: () => Promise<void> },
): Promise<void> {
  const height = page.viewportSize()?.height ?? 900;
  await page.setViewportSize({ width: 1279, height });
  await layouts.narrow();
  await expectInputKept(page, field, base, '宽度降到 1279');
  await page.setViewportSize({ width: 1440, height });
  await layouts.wide();
  await expectInputKept(page, field, base, '宽度回到 1440');
}
