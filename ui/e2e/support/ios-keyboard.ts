/**
 * @file ios-keyboard.ts
 * 真机 iPhone Safari 的屏幕键盘模拟（#1352）。
 *
 * 旧的模拟（cover-s18-support.ts / phone/scene.ts 的 setVisualViewport、keyboard.ts 的 simulateMobileKeyboard）
 * 只改 visualViewport.height，offsetTop 恒为 0、也不派发 scroll。真机 Safari 点进输入框时是这样的：
 *   1. visualViewport 变矮并派发 resize（这一刻 offsetTop 通常还是 0）；
 *   2. 随后 Safari 为了让输入框露出来，把可视区域在页面里往下平移，offsetTop 变大，只派发 scroll，不再派发 resize；
 *   3. 键盘收起时反过来：先 resize（高度变回、offsetTop 还留着），再 scroll（offsetTop 回 0）。
 * 页面里凡是只在 resize 时读 offsetTop 的排法，都会在第 2 步以后算错位置。
 *
 * 平移后屏幕上看到的位置 = 布局坐标 − offsetTop（position:fixed 的元素按布局视口排，可视区域在布局视口里被平移）。
 * 所以断言一律用 visualBox（减掉 offsetTop 的位置），键盘顶 = visualViewport.height。
 * 这套模拟里 Playwright 的窗口本身不动（和真机一样，iOS 弹键盘不缩布局视口）。
 */

import type { Locator, Page } from '@playwright/test';

export interface IosKeyboardOptions {
  /** 键盘高度（含输入法工具条），默认 336：390×844 的 iPhone 上 visualViewport 变成 508 高 */
  readonly keyboardHeight?: number;
  /** 弹起后 Safari 把可视区域往下平移的量（offsetTop），默认 120 */
  readonly pan?: number;
  /** 键盘附件栏高度（页面读 window.__kbAccessory）。默认 0：visualViewport 的高度已经把它算在键盘里 */
  readonly accessory?: number;
}

/** 屏幕上看到的位置：布局位置减去可视区域的平移量 */
export interface VisualBox {
  readonly top: number;
  readonly bottom: number;
  readonly left: number;
  readonly right: number;
}

interface IosVvState {
  height: number;
  offsetTop: number;
}

/** 按真机顺序弹起键盘：先 resize（offsetTop 0），再 scroll（offsetTop 变大） */
export async function raiseIosKeyboard(page: Page, options: IosKeyboardOptions = {}): Promise<void> {
  await raiseWith(page, options, options.accessory ?? 0);
}

/**
 * 按生产默认值弹起键盘（#1616）：生产上从来不设 window.__kbAccessory，页面读到的是 undefined、按代码里的兜底算。
 * raiseIosKeyboard 总会写一个数（默认 0），测不出兜底的影响，所以这里整个过程都不写它。
 */
export async function raiseIosKeyboardAsProduction(page: Page, options: Omit<IosKeyboardOptions, 'accessory'> = {}): Promise<void> {
  await raiseWith(page, options, undefined);
}

async function raiseWith(page: Page, options: IosKeyboardOptions, accessory: number | undefined): Promise<void> {
  const keyboardHeight = options.keyboardHeight ?? 336;
  const pan = options.pan ?? 120;
  await page.evaluate(
    ({ kb, pan: panBy, acc }) => {
      const vv = window.visualViewport;
      if (!vv) throw new Error('这个浏览器没有 visualViewport');
      const state: IosVvState = { height: window.innerHeight - kb, offsetTop: 0 };
      Reflect.set(window, '__iosVv', state);
      Object.defineProperty(vv, 'height', { configurable: true, get: () => state.height });
      Object.defineProperty(vv, 'offsetTop', { configurable: true, get: () => state.offsetTop });
      if (acc === undefined) Reflect.deleteProperty(window, '__kbAccessory');
      else Reflect.set(window, '__kbAccessory', acc);
      vv.dispatchEvent(new Event('resize'));
      state.offsetTop = panBy;
      vv.dispatchEvent(new Event('scroll'));
    },
    { kb: keyboardHeight, pan, acc: accessory },
  );
}

/** 按真机顺序收起键盘：先 resize（高度变回、offsetTop 还留着），再 scroll（offsetTop 回 0） */
export async function lowerIosKeyboard(page: Page): Promise<void> {
  await page.evaluate(() => {
    const vv = window.visualViewport;
    const state: unknown = Reflect.get(window, '__iosVv');
    if (!vv || typeof state !== 'object' || state === null || !('height' in state) || !('offsetTop' in state)) {
      throw new Error('先调用 raiseIosKeyboard');
    }
    Reflect.set(state, 'height', window.innerHeight);
    vv.dispatchEvent(new Event('resize'));
    Reflect.set(state, 'offsetTop', 0);
    vv.dispatchEvent(new Event('scroll'));
  });
}

/** 可视区域现在的高度（键盘顶的位置）和平移量 */
export async function visualViewportNow(page: Page): Promise<{ height: number; offsetTop: number }> {
  return page.evaluate(() => {
    const vv = window.visualViewport;
    if (!vv) throw new Error('这个浏览器没有 visualViewport');
    return { height: vv.height, offsetTop: vv.offsetTop };
  });
}

/** 元素在屏幕上看到的位置（布局位置减 offsetTop）；要求元素在页面里（不要求可见） */
export async function visualBox(locator: Locator): Promise<VisualBox> {
  return locator.evaluate((el) => {
    const r = el.getBoundingClientRect();
    const dy = window.visualViewport?.offsetTop ?? 0;
    return { top: r.top - dy, bottom: r.bottom - dy, left: r.left, right: r.right };
  });
}

/** 元素中心点在屏幕上点到的是不是它自己（或它里面的）：点的位置按平移量折回布局坐标 */
export async function centerHitsSelf(locator: Locator): Promise<boolean> {
  return locator.evaluate((el) => {
    const r = el.getBoundingClientRect();
    const hit = document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2);
    return hit !== null && el.contains(hit);
  });
}
