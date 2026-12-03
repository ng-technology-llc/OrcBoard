/**
 * 共用开页面帮手（#1298）。
 *
 * #1244 把画面按路由懒加载以后，`page.goto` 返回时外壳已经在，但画面的代码块可能还在路上，
 * 主区里只有一个 `[data-screen-loading]` 占位。用例紧接着断言画面内容，就会撞上「页面还没画出来」。
 * `gotoReady` 在 goto 之后等到：外壳的主区挂好、占位已被画面换下，才返回。
 * 等的是页面上的就绪标志，不是固定时间；用例里不再各自加等待。
 *
 * 自测见 `open-ready.selftest.e2e.ts`：代码块被扣住时不返回，放行后一返回画面已经在。
 * `ci` 的开页面帮手 `openCi` 自己带 goto，不经这里，由它自己的就绪标志（`.ci-cols`）负责。
 */
import type { Locator, Page } from '@playwright/test';

type GotoOptions = NonNullable<Parameters<Page['goto']>[1]>;

/** 外壳主区挂好、且没有画面加载占位：画面的代码块已下载并换上 */
export async function waitScreenReady(page: Page, timeout?: number): Promise<void> {
  await page.waitForFunction(
    () => document.querySelector('#main-content') !== null && document.querySelector('[data-screen-loading]') === null,
    undefined,
    timeout === undefined ? undefined : { timeout },
  );
}

export async function gotoReady(page: Page, url: string, options?: GotoOptions): Promise<void> {
  await page.goto(url, options);
  await waitScreenReady(page);
}

/**
 * 重载当前页，等到画面换下占位才返回（#2171）：给逐视口 reload 的用例用（B-home-124、B-home-127）。
 * reload 返回时外壳已经在，画面的代码块可能还在路上；紧跟着断言画面，机器一慢就撞上断言默认的 5 秒。
 *
 * 等法和 `gotoReady` 相同（`waitScreenReady`，不加时限，由用例总时限兜底）。
 * 复现用例：`ui/src/screens/home/home-reload-slow-2171.e2e.ts`。
 */
export async function reloadReady(page: Page): Promise<void> {
  await page.reload();
  await waitScreenReady(page);
}

/**
 * 点一下、等到换上的画面本身挂上才返回（#2171）：给「点一行就换画面」的用例用（B-shell-426 点领队行开工作台）。
 * 刚点完时旧画面还在、也还没有 `[data-screen-loading]` 占位，这时调 `waitScreenReady` 会当场返回，
 * 所以等的是新画面自己的 test-id。不加时限，由用例总时限兜底，和 `gotoReady` 一样。
 */
export async function clickReady(target: Locator, screenTestId: string): Promise<void> {
  await target.click();
  await target.page().getByTestId(screenTestId).first().waitFor({ state: 'attached' });
}
