import { errors, type Page } from '@playwright/test';

export type ViewportTuple = [width: number, height: number];

export interface ViewportSize {
  width: number;
  height: number;
}

export type ThemeName = 'light' | 'dark';

/**
 * 规范定义的十种视口尺寸（宽 × 高）
 */
export const VIEWPORTS: readonly ViewportTuple[] = [
  [390, 844],
  [768, 1024],
  [1024, 768],
  [1440, 900],
  [1920, 1080],
  [2560, 1080],
  [3440, 1440],
  [1080, 1920],
  [1440, 2560],
  [712, 1424],
] as const;

/**
 * 浅深两种配色主题
 */
export const THEMES: readonly ThemeName[] = ['light', 'dark'] as const;

/**
 * 900 到 1800 每 50 像素一档连续扫描宽度档
 */
export const CONTINUOUS_WIDTHS: readonly number[] = [
  900, 950, 1000, 1050, 1100, 1150, 1200, 1250, 1300, 1350, 1400, 1450, 1500,
  1550, 1600, 1650, 1700, 1750, 1800,
] as const;

/**
 * 条件等待的兜底：Node 端按毫秒封顶（setViewport 另在页面里按帧数封顶）。
 * 不用页面里的 Date.now / performance——画面用例会用 page.clock 把页面时钟定住，页面时钟的上限永远到不了。
 */
const WAIT_TIMEOUT_MS = 8000;
const MAX_FRAMES = 12;
/** 布局稳定的上限 */
const SETTLE_TIMEOUT_MS = 3000;

/**
 * 设置页面视口，并等到布局稳定：页面量到的宽高已是新值且又走过两帧；
 * 量不到新值（手机模拟下没有 viewport meta 的页面 innerWidth 恒为 980）时，走满 MAX_FRAMES 帧就返回。
 * 上限由 Node 端的 waitForFunction 超时兜底，不依赖页面时钟，也不固定睡眠。
 */
export async function setViewport(
  page: Page,
  width: number,
  height: number,
): Promise<void> {
  await page.setViewportSize({ width, height });
  await page
    .waitForFunction(
      ({ w, h, max }) => {
        const prev: unknown = Reflect.get(window, '__abVp');
        const frames = (typeof prev === 'number' ? prev : 0) + 1;
        const sized = window.innerWidth === w && window.innerHeight === h;
        if ((sized && frames >= 2) || frames >= max) {
          Reflect.deleteProperty(window, '__abVp');
          return true;
        }
        Reflect.set(window, '__abVp', frames);
        return false;
      },
      { w: width, h: height, max: MAX_FRAMES },
      { polling: 'raf', timeout: WAIT_TIMEOUT_MS },
    )
    .catch(() => undefined);
}

/**
 * 切换浅深配色主题，并等到换色真的生效：
 * 地址上的 dataset.theme 已是目标值，且一个已知 token（--paper、--ink 等）或 body 的计算色已变；
 * 本来就是目标主题时，最少等两帧 requestAnimationFrame。
 * 等不到就报错（#1917 U·四·S5）：页面不认目标主题（颜色一直不变）、或者把 data-theme 改回去了，
 * 都不当作已经换好——原来走满 12 帧照常返回，「暗色」扫的其实是亮色，照样绿。
 * 上限由 Node 端的 waitForFunction 超时兜底，不依赖页面时钟（page.clock 会把它定住）。
 */
export async function setTheme(page: Page, theme: ThemeName): Promise<void> {
  await page.evaluate((t) => {
    const root = document.documentElement;
    const probe = (): string => {
      const rs = getComputedStyle(root);
      const bs = getComputedStyle(document.body);
      return [
        ...['--paper', '--ink', '--ink-2', '--wash'].map((n) => rs.getPropertyValue(n).trim()),
        bs.color,
        bs.backgroundColor,
      ].join('|');
    };
    const prefersDark = window.matchMedia('(prefers-color-scheme: dark)').matches;
    const before = probe();
    const was = root.dataset.theme ?? (prefersDark ? 'dark' : 'light');
    root.dataset.theme = t;
    try {
      localStorage.setItem('ab-theme', t);
    } catch {
      // 在 about:blank 等无 origin 环境下安全忽略 localStorage 限制
    }
    window.dispatchEvent(new Event('themechange'));
    Reflect.set(window, '__abTheme', { before, was, frames: 0, probe });
  }, theme);
  try {
    await page.waitForFunction(
      ({ t }) => {
        const st: unknown = Reflect.get(window, '__abTheme');
        if (
          typeof st !== 'object' || st === null ||
          !('probe' in st) || typeof st.probe !== 'function' ||
          !('before' in st) || !('was' in st) || !('frames' in st) || typeof st.frames !== 'number'
        ) {
          return true;
        }
        const frames = st.frames + 1;
        Reflect.set(st, 'frames', frames);
        const applied = document.documentElement.dataset.theme === t;
        const colorChanged = String(st.probe()) !== st.before;
        const done = applied && frames >= 2 && (st.was === t || colorChanged);
        if (done) Reflect.deleteProperty(window, '__abTheme');
        return done;
      },
      { t: theme },
      { polling: 'raf', timeout: WAIT_TIMEOUT_MS },
    );
  } catch (err) {
    if (!(err instanceof errors.TimeoutError)) throw err;
    const now = await page
      .evaluate(() => {
        const st: unknown = Reflect.get(window, '__abTheme');
        Reflect.deleteProperty(window, '__abTheme');
        const changed =
          typeof st === 'object' && st !== null && 'probe' in st && typeof st.probe === 'function' && 'before' in st
            ? String(st.probe()) !== st.before
            : false;
        return { theme: document.documentElement.dataset.theme ?? '', changed };
      })
      .catch(() => ({ theme: '?', changed: false }));
    throw new Error(
      `setTheme：${WAIT_TIMEOUT_MS / 1000} 秒没换成 ${theme}（页面 data-theme=${now.theme}，` +
        `${now.changed ? '颜色变了' : '--paper、--ink 和 body 颜色都没变'}）`,
    );
  }
}

/**
 * 等页面布局稳定再量：字体已就绪，且可点控件和页面宽度的位置连续三帧不变。
 * 画面刚打开时（数据、字体、折行还在落定）量会量到过渡状态，例如窄宽度下顶栏按钮暂时叠在一起。
 * 3 秒还在动就报「布局 3 秒没稳定」（#1917 U·四·S7），不当作稳定接着量：量到过渡状态报出来的是版式错，查错方向就偏了。
 * 上限由 Node 端按毫秒封顶，不依赖页面时钟，不固定睡眠。
 */
export async function waitLayoutSettled(page: Page): Promise<void> {
  await page.evaluate(() => document.fonts.ready.then(() => undefined)).catch(() => undefined);
  try {
    await page.waitForFunction(
      () => {
        const sig = [
          document.documentElement.scrollWidth,
          document.documentElement.scrollHeight,
          ...Array.from(document.querySelectorAll('button, a, input, select, textarea, [role="button"], h1, h2')).map(
            (el) => {
              const r = el.getBoundingClientRect();
              return `${Math.round(r.left)},${Math.round(r.top)},${Math.round(r.width)},${Math.round(r.height)}`;
            },
          ),
        ].join(';');
        const prev: unknown = Reflect.get(window, '__abSettle');
        const old = typeof prev === 'object' && prev !== null && 'sig' in prev && 'same' in prev ? prev : null;
        const same = old && old.sig === sig && typeof old.same === 'number' ? old.same + 1 : 0;
        if (same >= 3) {
          Reflect.deleteProperty(window, '__abSettle');
          return true;
        }
        Reflect.set(window, '__abSettle', { sig, same });
        return false;
      },
      undefined,
      { polling: 'raf', timeout: SETTLE_TIMEOUT_MS },
    );
  } catch (err) {
    if (!(err instanceof errors.TimeoutError)) throw err;
    await page.evaluate(() => Reflect.deleteProperty(window, '__abSettle')).catch(() => undefined);
    throw new Error(
      `布局 ${SETTLE_TIMEOUT_MS / 1000} 秒没稳定：页面宽高或可点控件、标题的位置一直在变，连续三帧不变都等不到`,
    );
  }
}
