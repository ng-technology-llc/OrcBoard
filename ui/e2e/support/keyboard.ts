/**
 * @file keyboard.ts
 * 手机键盘视口模拟 (G5) 与 WebKit 兼容替代说明
 *
 * -----------------------------------------------------------------------------
 * WebKit 兼容判定与替代方案说明
 * -----------------------------------------------------------------------------
 * 1. 架构限制与差异：
 *    - WebKit 内核（Playwright WebKit / Safari）不具备 Chrome DevTools Protocol (CDP) 接口，
 *      因此无法直接调用 Chromium 专有的 CDP `Input.imeSetComposition` 指令进行底层输入法合成。
 *
 * 2. WebKit 能够直接原生判定的门槛：
 *    - G1（状态切换被替换节点数 ≤ 1）：
 *      由 DOM 原生 MutationObserver 监听统计，WebKit 完全支持并能够自动判定。
 *    - G2（追加消息仅插入 1 个节点，向上滚动保持位置，在底部保持在底部）：
 *      基于 MutationObserver 及 DOM scrollTop/scrollHeight 原生属性，WebKit 完全支持并能够自动判定。
 *    - G4（无手写焦点找回与白名单 hack）：
 *      静态规则与通用 DOM 规范检测，WebKit 完全支持。
 *    - G5（iPhone 390x430 视口下输入区与最新消息可见）：
 *      基于视口调整与 DOM getBoundingClientRect 几何判定，WebKit 完全支持并能够自动判定。
 *
 * 3. WebKit 上的 IME 组字替代方案：
 *    - 在 WebKit 环境下判定组字保护时，采用 W3C 标准 DOM Level 3 CompositionEvent 规范替代 CDP：
 *      ① 聚焦目标输入元素；
 *      ② 派发 compositionstart 事件，将组件或浏览器的输入状态置为 isComposing=true；
 *      ③ 派发 compositionupdate 事件更新预选字符串（如 'n' -> 'ni' -> '你好'）；
 *      ④ 组字进行中按 Enter 键时，派发带有 isComposing=true（或 keyCode=229）的 keydown 事件；
 *      ⑤ 组字确认上屏时，使用 document.execCommand('insertText') 或直接写入文本并派发 input 事件，
 *         随后派发 compositionend 事件将 isComposing 置为 false；
 *      ⑥ 上屏后再次按 Enter 键，派发正常的 keydown 事件验证正式提交动作。
 * -----------------------------------------------------------------------------
 */

import type { Page } from '@playwright/test';

export interface G5ViewportOptions {
  /** 视口宽度，默认 390 (iPhone 标准宽度) */
  readonly width?: number;
  /** 可视高度，默认 430 (模拟软键盘弹起后屏幕剩余的可视高度) */
  readonly height?: number;
}

export interface G5Elements {
  /** 输入区域选择器 */
  readonly inputSelector: string;
  /** 对话列表最后一条消息选择器 */
  readonly lastMessageSelector: string;
}

export interface VisibilityCheckResult {
  readonly isInputVisible: boolean;
  readonly isLastMessageVisible: boolean;
  readonly inputRect: { readonly top: number; readonly bottom: number };
  readonly lastMessageRect: { readonly top: number; readonly bottom: number };
}

/**
 * 模拟手机软键盘弹起（将视口设为 390x430）
 */
export async function simulateMobileKeyboard(
  page: Page,
  options: G5ViewportOptions = {}
): Promise<void> {
  const width = options.width ?? 390;
  const height = options.height ?? 430;
  await page.setViewportSize({ width, height });
}

/**
 * 恢复默认手机全屏视口 (390x844)
 */
export async function restoreMobileViewport(page: Page): Promise<void> {
  await page.setViewportSize({ width: 390, height: 844 });
}

interface G5Measure {
  readonly inputRect: { readonly top: number; readonly bottom: number };
  readonly lastMessageRect: { readonly top: number; readonly bottom: number };
  /** 输入框中心点 elementFromPoint 命中的元素是不是它自己或框内的元素（#1252：几何在视口内、屏幕上被别的层盖住时不算可见） */
  readonly inputCenterHitSelf: boolean;
  /** 中心点命中的是哪个元素（判失败时写进错误里） */
  readonly inputCenterHit: string;
}

const G5_STABLE_TIMEOUT_MS = 5000;

/** 量一次输入区和最后一条消息的位置，以及输入框中心点命中谁 */
async function measureG5(page: Page, elements: G5Elements): Promise<G5Measure> {
  return await page.evaluate(
    ({ inputSel, msgSel }) => {
      const inputEl = document.querySelector(inputSel);
      const msgEl = document.querySelector(msgSel);
      if (!inputEl) throw new Error(`assertG5Visibility 未找到输入区元素: ${inputSel}`);
      if (!msgEl) throw new Error(`assertG5Visibility 未找到最后一条消息元素: ${msgSel}`);
      const inRect = inputEl.getBoundingClientRect();
      const msgRect = msgEl.getBoundingClientRect();
      const hit = document.elementFromPoint(inRect.left + inRect.width / 2, inRect.top + inRect.height / 2);
      const cls = hit && typeof hit.className === 'string' ? hit.className.split(' ')[0] : '';
      return {
        inputRect: { top: inRect.top, bottom: inRect.bottom },
        lastMessageRect: { top: msgRect.top, bottom: msgRect.bottom },
        inputCenterHitSelf: hit !== null && (hit === inputEl || inputEl.contains(hit)),
        inputCenterHit: hit ? `${hit.tagName.toLowerCase()}${cls ? `.${cls}` : ''}` : '无',
      };
    },
    { inputSel: elements.inputSelector, msgSel: elements.lastMessageSelector },
  );
}

function sameMeasure(a: G5Measure, b: G5Measure): boolean {
  return (
    a.inputRect.top === b.inputRect.top &&
    a.inputRect.bottom === b.inputRect.bottom &&
    a.lastMessageRect.top === b.lastMessageRect.top &&
    a.lastMessageRect.bottom === b.lastMessageRect.bottom &&
    a.inputCenterHitSelf === b.inputCenterHitSelf &&
    a.inputCenterHit === b.inputCenterHit
  );
}

/**
 * 等布局停稳：隔一个渲染帧连续量三次，三次位置一致才算停稳（过渡动画、重排还在动时前后两次不会一样）。
 * 上限 5 秒，到了还在动就判失败，不拿动到一半的位置去判。
 */
async function waitG5LayoutStable(page: Page, elements: G5Elements): Promise<G5Measure> {
  const startedAt = Date.now();
  let previous = await measureG5(page, elements);
  let agreeing = 1;
  while (agreeing < 3) {
    if (Date.now() - startedAt > G5_STABLE_TIMEOUT_MS) {
      throw new Error(`G5 判定失败: 改视口后 ${G5_STABLE_TIMEOUT_MS} 毫秒内布局没有停稳`);
    }
    await page.evaluate(() => new Promise<void>((resolve) => requestAnimationFrame(() => resolve())));
    const current = await measureG5(page, elements);
    agreeing = sameMeasure(previous, current) ? agreeing + 1 : 1;
    previous = current;
  }
  return previous;
}

/**
 * 断言在 390x430 可视高度下，输入区域与最后一条消息都完整落在可视范围内（G5）：
 * 改视口后先等布局停稳再量，且 top >= 0、bottom <= 可视高度（只露出一部分不算可见）；
 * 几何在视口内还要看屏幕上那一块到底是不是框：中心点 elementFromPoint 必须命中框自己或框内的元素，
 * 否则就是「几何在视口内、一个像素不显示」（#1252，诊断 S41a-diag-V4 第 9 节：框落在 0 高的裁剪框外、
 * 被底部切换条或提醒条盖住，旧判定都算通过）
 */
export async function assertG5Visibility(
  page: Page,
  elements: G5Elements,
  options: G5ViewportOptions = {}
): Promise<VisibilityCheckResult> {
  const width = options.width ?? 390;
  const height = options.height ?? 430;

  await simulateMobileKeyboard(page, { width, height });

  const measured = await waitG5LayoutStable(page, elements);
  const { inputRect, lastMessageRect } = measured;
  const result: VisibilityCheckResult = {
    isInputVisible: inputRect.top >= 0 && inputRect.bottom <= height && measured.inputCenterHitSelf,
    isLastMessageVisible: lastMessageRect.top >= 0 && lastMessageRect.bottom <= height,
    inputRect,
    lastMessageRect,
  };

  if (!result.isInputVisible) {
    const covered = inputRect.top >= 0 && inputRect.bottom <= height;
    throw new Error(
      covered
        ? `G5 判定失败: 在可视高度 ${height} 下输入框被遮挡（top: ${inputRect.top}, bottom: ${inputRect.bottom}；中心点命中的是 ${measured.inputCenterHit}，不是输入框）`
        : `G5 判定失败: 在可视高度 ${height} 下输入框不可见（top: ${inputRect.top}, bottom: ${inputRect.bottom}）`,
    );
  }

  if (!result.isLastMessageVisible) {
    throw new Error(
      `G5 判定失败: 在可视高度 ${height} 下最后一条消息被遮挡（top: ${lastMessageRect.top}, bottom: ${lastMessageRect.bottom}）`
    );
  }

  return result;
}

/**
 * WebKit 标准事件替代方案：模拟输入法组字阶段与上屏
 * 供在无 CDP 支持的 WebKit 环境下运行
 */
export async function simulateWebKitComposition(
  page: Page,
  inputSelector: string,
  pinyinSequence: readonly string[],
  commitText: string
): Promise<void> {
  await page.focus(inputSelector);

  await page.evaluate(
    ({ selector, pinyins, commit }) => {
      const el = document.querySelector(selector);
      if (!(el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement)) {
        throw new Error(`找不到输入框或不是输入元素: ${selector}`);
      }

      // 1. 开始组字
      el.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }));

      // 2. 依次更新拼音预览
      for (const py of pinyins) {
        el.dispatchEvent(
          new CompositionEvent('compositionupdate', {
            bubbles: true,
            data: py,
          })
        );
      }

      // 3. 上屏提交
      el.value = (el.value || '') + commit;
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(
        new CompositionEvent('compositionend', {
          bubbles: true,
          data: commit,
        })
      );
    },
    {
      selector: inputSelector,
      pinyins: pinyinSequence,
      commit: commitText,
    }
  );
}
