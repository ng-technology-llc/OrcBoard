import type { CDPSession, Page } from '@playwright/test';

declare global {
  interface HTMLElement {
    __g3DomId?: string;
  }
}

export interface ImeCompositionSequence {
  readonly pinyinSteps: readonly string[]; // 例如 ['n', 'ni', '你好']
  readonly commitText: string; // 例如 '你好'
}

export interface ImeEnterOptions {
  /** 目标输入框选择器 */
  readonly inputSelector: string;
  /** 获取当前提交计数的异步函数 */
  readonly getSubmitCount: () => Promise<number>;
  /** 组字序列，默认 n -> ni -> 你好 */
  readonly sequence?: ImeCompositionSequence;
  /** 上屏后等待提交计数的超时上限（毫秒），不小于 1000，默认 2000 */
  readonly submitTimeoutMs?: number;
  /** 组字前先写进框里的草稿，默认「草稿」；框是空的会让组字保护删掉也看不出来 */
  readonly draft?: string;
  /** 「之后没再发生什么」的稳定窗口（毫秒），不小于 1000，默认 1000；组字中回车后、上屏回车到达目标数后，计数都要在窗口内保持不变，盖住延迟到达的提交 */
  readonly stableWindowMs?: number;
}

const STABLE_WINDOW_MS = 1000;
const MIN_STABLE_WINDOW_MS = 1000;

export interface G3ChangeTriggers {
  /** 1. 状态变化触发 */
  readonly onStatusChange: () => Promise<void>;
  /** 2. 列表追加触发 */
  readonly onListAppend: () => Promise<void>;
  /** 3. 卡片题目变化触发 */
  readonly onCardTitleChange: () => Promise<void>;
  /** 4. 宽度跨 1280 触发（例如 1270 <-> 1300） */
  readonly onWidthCross1280: () => Promise<void>;
}

export interface G3CheckOptions {
  readonly inputSelector: string;
  readonly triggers: G3ChangeTriggers;
  readonly initialValue?: string;
}

interface InputSnapshot {
  readonly instanceId: string;
  readonly isFocused: boolean;
  readonly value: string;
  readonly selectionStart: number | null;
  readonly selectionEnd: number | null;
  readonly scrollTop: number;
}

/**
 * 只有 chromium 才有 CDP：chromium 下组字一律走 CDP，CDP 报的任何错都原样抛出（不悄悄改走更弱的合成事件）；
 * 其它浏览器（如 WebKit）没有 CDP，才降级为浏览器标准的 CompositionEvent。
 */
function supportsCdp(page: Page): boolean {
  return page.context().browser()?.browserType().name() === 'chromium';
}

/** 等 ms 毫秒（宏任务），只用于让事件环派发、不拿来当判定依据 */
async function settle(page: Page): Promise<void> {
  await page.evaluate(() => new Promise<void>((resolve) => setTimeout(resolve, 0)));
}

/** 用 CDP 发组字的每一步（停在组字中，不上屏） */
async function cdpCompose(page: Page, cdp: CDPSession, steps: readonly string[]): Promise<void> {
  for (const step of steps) {
    await cdp.send('Input.imeSetComposition', {
      text: step,
      selectionStart: step.length,
      selectionEnd: step.length,
    });
    await settle(page);
  }
}

/** 用合成事件进入组字中（不上屏） */
async function syntheticCompose(page: Page, sel: string, steps: readonly string[]): Promise<void> {
  await page.evaluate(
    ({ sel: s, steps: st }) => {
      const el = document.querySelector(s);
      if (!(el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement)) {
        throw new Error(`找不到输入元素: ${s}`);
      }
      el.dispatchEvent(new CompositionEvent('compositionstart', { bubbles: true }));
      for (const step of st) {
        el.dispatchEvent(new CompositionEvent('compositionupdate', { bubbles: true, data: step }));
      }
    },
    { sel, steps },
  );
}

/** 用合成事件上屏：写入上屏字、input、compositionend */
async function syntheticCommit(page: Page, sel: string, commit: string): Promise<void> {
  await page.evaluate(
    ({ sel: s, commit: c }) => {
      const el = document.querySelector(s);
      if (!(el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement)) {
        throw new Error(`找不到输入元素: ${s}`);
      }
      el.value = (el.value || '') + c;
      el.dispatchEvent(new Event('input', { bubbles: true }));
      el.dispatchEvent(new CompositionEvent('compositionend', { bubbles: true, data: c }));
    },
    { sel, commit },
  );
}

/**
 * 不支持 CDP 的浏览器（WebKit）上「组字中按回车，再上屏」：组字开始、逐段更新，派发输入法吃掉的回车
 * （keydown，isComposing、keyCode 229）；afterEnter 在回车之后、上屏之前跑（用例在这里判「回车发没发」），
 * 再上屏（写入字、input、组字结束）。和 assertImeEnterBehavior 的替代路径同一套，给要自己判「回车发不发」的用例用（手机答题卡回车是换行，#1987）。
 */
export async function syntheticComposeEnterCommit(
  page: Page,
  inputSelector: string,
  sequence: ImeCompositionSequence,
  afterEnter: () => Promise<void>,
): Promise<void> {
  await syntheticCompose(page, inputSelector, sequence.pinyinSteps);
  await dispatchComposingEnter(page, inputSelector);
  await flushEventLoop(page);
  await afterEnter();
  await syntheticCommit(page, inputSelector, sequence.commitText);
}

/**
 * 通过 CDP 执行底层 IME 组字序列（chromium）；非 chromium 用浏览器标准 CompositionEvent
 */
export async function runImeComposition(
  page: Page,
  inputSelector: string,
  sequence: ImeCompositionSequence = {
    pinyinSteps: ['n', 'ni', '你好'],
    commitText: '你好',
  }
): Promise<{ readonly usedCdp: boolean }> {
  await page.focus(inputSelector);

  if (!supportsCdp(page)) {
    await syntheticCompose(page, inputSelector, sequence.pinyinSteps);
    await syntheticCommit(page, inputSelector, sequence.commitText);
    return { usedCdp: false };
  }

  const cdp = await page.context().newCDPSession(page);
  try {
    await cdpCompose(page, cdp, sequence.pinyinSteps);
    await cdp.send('Input.insertText', { text: sequence.commitText });
  } finally {
    await cdp.detach().catch(() => undefined);
  }
  return { usedCdp: true };
}

/**
 * 确定的事件排空办法：连续等待两个 requestAnimationFrame 加一个宏任务（setTimeout 0），
 * 保证所有按键事件派发、渲染帧及微任务/宏任务队列排空，不依赖固定时长的小睡眠。
 */
async function flushEventLoop(page: Page): Promise<void> {
  await page.evaluate(() => {
    return new Promise<void>((resolve) => {
      requestAnimationFrame(() => {
        requestAnimationFrame(() => {
          setTimeout(resolve, 0);
        });
      });
    });
  });
}

/** 读输入框当前的值 */
async function readValue(page: Page, sel: string): Promise<string> {
  return page.evaluate((s) => {
    const el = document.querySelector(s);
    if (!(el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement)) {
      throw new Error(`找不到输入元素: ${s}`);
    }
    return el.value;
  }, sel);
}

const DEFAULT_DRAFT = '草稿';

/**
 * 判定核心规则：
 * 组字中按回车不提交、也不清掉框里原有的字；上屏本身不提交；上屏后按回车提交恰好一次，
 * 并且在稳定窗口内没有延迟到达的第二次提交。
 * 组字前先往框里写入草稿：框是空的时，提交函数遇到空文本本来就直接返回，组字保护删掉也看不出来。
 */
export async function assertImeEnterBehavior(
  page: Page,
  options: ImeEnterOptions
): Promise<void> {
  const { inputSelector, getSubmitCount } = options;
  const sequence = options.sequence ?? {
    pinyinSteps: ['n', 'ni', '你好'],
    commitText: '你好',
  };
  const draft = options.draft ?? DEFAULT_DRAFT;
  const stableMs = Math.max(options.stableWindowMs ?? STABLE_WINDOW_MS, MIN_STABLE_WINDOW_MS);

  await page.focus(inputSelector);
  await page.fill(inputSelector, draft);
  const initialCount = await getSubmitCount();

  const cdp = supportsCdp(page) ? await page.context().newCDPSession(page) : null;
  try {
    // 1. 启动并停留在组字阶段 (n -> ni -> 你好，未上屏)
    if (cdp) {
      await cdpCompose(page, cdp, sequence.pinyinSteps);
    } else {
      await syntheticCompose(page, inputSelector, sequence.pinyinSteps);
    }

    // 2. 组字中按下回车：提交数不变（在稳定窗口内一直不变），框里原有的字还在。
    // chromium 里真输入法会吃掉这次按键，用真按键；其它浏览器合成事件吃不掉，
    // 真按键会让输入框插进换行，所以派发 isComposing=true、keyCode=229 的 keydown（浏览器给输入法按键的样子）
    if (cdp) {
      await page.keyboard.press('Enter');
    } else {
      await dispatchComposingEnter(page, inputSelector);
    }
    await expectCountStays(page, getSubmitCount, initialCount, stableMs, (now) =>
      `IME 判定失败: 组字过程中按下 Enter 触发了提交（期望提交数不变为 ${initialCount}，实际增加到了 ${now}）`
    );
    const valueAfterComposingEnter = await readValue(page, inputSelector);
    if (!valueAfterComposingEnter.includes(draft)) {
      throw new Error(
        `IME 判定失败: 组字过程中按下 Enter 把输入框里原有的字清掉了（原有 "${draft}"，现在 "${valueAfterComposingEnter}"）`
      );
    }

    // 3. 组字确认上屏；上屏本身不是提交
    if (cdp) {
      await cdp.send('Input.insertText', { text: sequence.commitText });
    } else {
      await syntheticCommit(page, inputSelector, sequence.commitText);
    }
    await flushEventLoop(page);
    const countAfterCommit = await getSubmitCount();
    if (countAfterCommit !== initialCount) {
      throw new Error(
        `IME 判定失败: 上屏本身触发了提交（期望提交数仍为 ${initialCount}，实际为 ${countAfterCommit}）`
      );
    }
  } finally {
    await cdp?.detach().catch(() => undefined);
  }

  // 4. 上屏后再次按下回车，验证正式提交一次
  await page.keyboard.press('Enter');

  // 带上限不小于 1 秒的轮询等待提交计数增至 initialCount + 1
  const targetCount = initialCount + 1;
  const timeoutMs = Math.max(options.submitTimeoutMs ?? 2000, 1000);
  const startTime = Date.now();
  let countAfterCommittedEnter = await getSubmitCount();

  while (countAfterCommittedEnter < targetCount && Date.now() - startTime < timeoutMs) {
    await flushEventLoop(page);
    countAfterCommittedEnter = await getSubmitCount();
  }

  if (countAfterCommittedEnter !== targetCount) {
    throw new Error(
      `IME 判定失败: 上屏后按下 Enter 未正确提交（期望提交数增至 ${targetCount}，实际为 ${countAfterCommittedEnter}）`
    );
  }

  // 5. 稳定窗口：到达目标数以后，窗口内计数必须一直是目标数。
  // 延迟到达的第二次提交（例如 compositionend 与 Enter 各发一次、其中一次晚到）会在这里露出来。
  await expectCountStays(page, getSubmitCount, targetCount, stableMs, (now) =>
    `IME 判定失败: 上屏后按下 Enter 触发了多次提交（期望提交数为 ${targetCount}，实际增加到了 ${now}）`
  );
}

/** 计数在 windowMs 毫秒内必须一直等于 expected；变了就用 message 报错 */
async function expectCountStays(
  page: Page,
  getSubmitCount: () => Promise<number>,
  expected: number,
  windowMs: number,
  message: (now: number) => string,
): Promise<void> {
  const until = Date.now() + windowMs;
  do {
    await flushEventLoop(page);
    const now = await getSubmitCount();
    if (now !== expected) throw new Error(message(now));
  } while (Date.now() < until);
}

/** 向输入框派发「输入法吃掉的回车」：keydown，isComposing=true、keyCode=229 */
async function dispatchComposingEnter(page: Page, sel: string): Promise<void> {
  await page.evaluate((s) => {
    const el = document.querySelector(s);
    if (!(el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement)) {
      throw new Error(`找不到输入元素: ${s}`);
    }
    el.dispatchEvent(
      new KeyboardEvent('keydown', {
        key: 'Enter',
        keyCode: 229,
        isComposing: true,
        bubbles: true,
        cancelable: true,
      }),
    );
  }, sel);
}

/**
 * 获取输入框状态快照及实例标识
 */
async function getInputSnapshot(page: Page, inputSelector: string): Promise<InputSnapshot> {
  return await page.evaluate((sel) => {
    const el = document.querySelector(sel);

    if (!(el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement)) {
      throw new Error(`找不到输入元素: ${sel}`);
    }

    if (!el.__g3DomId) {
      el.__g3DomId = `dom_${Math.random().toString(36).slice(2)}`;
    }

    const isFocused = document.activeElement === el;
    return {
      instanceId: el.__g3DomId,
      isFocused,
      value: el.value,
      selectionStart: el.selectionStart,
      selectionEnd: el.selectionEnd,
      scrollTop: el.scrollTop,
    };
  }, inputSelector);
}

const DEFAULT_G3_DRAFT = '草稿 abc';

/**
 * G3 判定帮手：
 * 先在框里放好草稿、把光标放在草稿中间，再进入组字途中；依次触发四种变化（状态变化、列表追加、
 * 卡片题目变化、宽度跨 1280），每个触发返回后先把事件环排空再拍快照，并在又排空一次后再拍一次
 * （晚到的重画也要抓到），判定值、选区、scrollTop、焦点不变且节点未重建。
 * 触发函数自己负责先等到可观察的结果（新消息出现、版式切换后某元素出现或消失、状态词变化）再返回。
 * 草稿：`initialValue`，没给时沿用框里已有的字，框是空的才用默认草稿。
 */
export async function assertG3Stability(page: Page, options: G3CheckOptions): Promise<void> {
  const { inputSelector, triggers } = options;

  await page.focus(inputSelector);

  // 写入草稿，光标放在草稿中间（不是 0，也不是末尾）
  const draft = await page.evaluate(
    ({ sel, initial, fallback }) => {
      const el = document.querySelector(sel);
      if (!(el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement)) {
        throw new Error(`找不到输入元素: ${sel}`);
      }
      const text = initial ?? (el.value || fallback);
      if (text.length < 2) throw new Error(`G3 草稿至少要两个字才能把光标放在中间: "${text}"`);
      if (el.value !== text) {
        el.value = text;
        el.dispatchEvent(new Event('input', { bubbles: true }));
      }
      const mid = Math.floor(text.length / 2);
      el.setSelectionRange(mid, mid);
      return text;
    },
    { sel: inputSelector, initial: options.initialValue, fallback: DEFAULT_G3_DRAFT },
  );

  const preSnap = await getInputSnapshot(page, inputSelector);
  if (preSnap.value !== draft || preSnap.selectionStart !== preSnap.selectionEnd || preSnap.selectionStart !== Math.floor(draft.length / 2)) {
    throw new Error(
      `G3 判定失败: 写入草稿后框里的值或光标不对（值 "${preSnap.value}"，光标 [${preSnap.selectionStart}, ${preSnap.selectionEnd}]）`
    );
  }

  // 进入组字途中
  await syntheticCompose(page, inputSelector, ['nihao']);
  await flushEventLoop(page);

  const baseSnap = await getInputSnapshot(page, inputSelector);
  if (
    baseSnap.value !== preSnap.value ||
    baseSnap.selectionStart !== preSnap.selectionStart ||
    baseSnap.selectionEnd !== preSnap.selectionEnd
  ) {
    throw new Error(
      `G3 判定失败: 进入组字时框里的值或光标就变了（前: "${preSnap.value}" [${preSnap.selectionStart}, ${preSnap.selectionEnd}]，后: "${baseSnap.value}" [${baseSnap.selectionStart}, ${baseSnap.selectionEnd}]）`
    );
  }

  const steps = [
    { name: '状态变化', action: triggers.onStatusChange },
    { name: '列表追加', action: triggers.onListAppend },
    { name: '卡片题目变化', action: triggers.onCardTitleChange },
    { name: '宽度跨 1280', action: triggers.onWidthCross1280 },
  ];

  for (const step of steps) {
    await step.action();

    // 触发返回后排空一次拍一次，再排空一次拍一次：晚到的重画也要抓到
    for (let round = 0; round < 2; round += 1) {
      await flushEventLoop(page);
      const currentSnap = await getInputSnapshot(page, inputSelector);

      // 1. DOM 节点是否被重建
      if (currentSnap.instanceId !== baseSnap.instanceId) {
        throw new Error(`G3 判定失败: [${step.name}] 触发后输入框 DOM 节点被重建`);
      }

      // 2. 焦点是否丢失
      if (!currentSnap.isFocused) {
        throw new Error(`G3 判定失败: [${step.name}] 触发后输入框丢失了焦点`);
      }

      // 3. 内容是否被覆盖或丢失
      if (currentSnap.value !== baseSnap.value) {
        throw new Error(
          `G3 判定失败: [${step.name}] 触发后输入框内容发生改变（前: "${baseSnap.value}", 后: "${currentSnap.value}"）`
        );
      }

      // 4. 光标/选区是否改变
      if (
        currentSnap.selectionStart !== baseSnap.selectionStart ||
        currentSnap.selectionEnd !== baseSnap.selectionEnd
      ) {
        throw new Error(
          `G3 判定失败: [${step.name}] 触发后光标选区发生改变（前: [${baseSnap.selectionStart}, ${baseSnap.selectionEnd}], 后: [${currentSnap.selectionStart}, ${currentSnap.selectionEnd}]）`
        );
      }

      // 5. scrollTop 滚动位置是否改变
      if (currentSnap.scrollTop !== baseSnap.scrollTop) {
        throw new Error(
          `G3 判定失败: [${step.name}] 触发后 scrollTop 滚动位置改变（前: ${baseSnap.scrollTop}, 后: ${currentSnap.scrollTop}）`
        );
      }
    }
  }
}
