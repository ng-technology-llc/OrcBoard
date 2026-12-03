#!/usr/bin/env node
/**
 * 页面闲置请求数（#2703）：真页面连真后台，停在首页不动，数请求和推送事件。
 *
 * 用法：node ui/scripts/idle-page.mjs <看板地址> [可见秒数=180] [后台秒数=120]
 * 由 tools/idle_budget.py page 调用；标准输出只有一行 JSON，其余说明写标准错误。
 *
 * - 首屏画完（首页在、看板和简报都回了、推送发来 hello、请求静下来）才开始数；首屏自己的请求单独记在 load，不进 visible。
 * - 写状态的三个接口（STUBBED）桩回 200 {}，不算空转，单独记在 stubbed；其余请求照常走真后台。
 * - 切后台的做法同诊断 #2669：改 document.visibilityState、document.hidden 再派发 visibilitychange
 *   （无头 Chromium 没有真的标签页切换）。切换当下触发的请求算在 hidden 里。
 * - 推送事件用 CDP 的 Network.eventSourceMessageReceived 数，不改页面里的 EventSource。
 * - 环境变量 CHROME_PATH 可另指浏览器（同 ui/playwright.config.ts），不设用 Playwright 自带的 Chromium。
 */
import { chromium } from '@playwright/test';

const STUBBED = new Set(['/api/seen', '/api/presence', '/api/catchup/shown']);
const READY_TIMEOUT_MS = 60_000;
/** 首屏之后连续这么久没有新请求算静下来 */
const QUIET_MS = 2_000;
/** 一直静不下来（页面在频繁重取）也开始数：那正是要量的 */
const QUIET_LIMIT_MS = 15_000;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function usage() {
  console.error('用法：node ui/scripts/idle-page.mjs <看板地址> [可见秒数=180] [后台秒数=120]');
  process.exit(2);
}

const [target, visibleArg = '180', hiddenArg = '120'] = process.argv.slice(2);
const visibleSeconds = Number(visibleArg);
const hiddenSeconds = Number(hiddenArg);
if (!target || !(visibleSeconds > 0) || !(hiddenSeconds > 0)) usage();
const base = new URL('/', target);
if (base.port === '7788') {
  console.error('拒绝：7788 是线上看板端口，不能用于闲置检查');
  process.exit(2);
}

const newPhase = (seconds) => ({
  seconds, board: 0, board_since: 0, catchup: 0, other: 0, stubbed: 0, sse: {}, paths: {},
});
const phases = { load: newPhase(0), visible: newPhase(visibleSeconds), hidden: newPhase(hiddenSeconds) };
let current = phases.load;
let lastRequestAt = Date.now();

function countRequest(request) {
  const url = new URL(request.url());
  if (url.protocol !== 'http:' && url.protocol !== 'https:') return; // data:、blob: 不走网络
  lastRequestAt = Date.now();
  const key = `${request.method()} ${url.pathname}`;
  current.paths[key] = (current.paths[key] ?? 0) + 1;
  if (STUBBED.has(url.pathname)) current.stubbed += 1;
  else if (url.pathname === '/api/board') current[url.searchParams.has('since') ? 'board_since' : 'board'] += 1;
  else if (url.pathname === '/api/catchup') current.catchup += 1;
  else current.other += 1;
}

const browser = await chromium.launch(
  process.env.CHROME_PATH ? { executablePath: process.env.CHROME_PATH } : {},
);
try {
  const context = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  context.on('request', countRequest);
  await context.route(
    (url) => STUBBED.has(url.pathname),
    (route) => route.fulfill({ status: 200, contentType: 'application/json', body: '{}' }),
  );
  const page = await context.newPage();

  const cdp = await context.newCDPSession(page);
  await cdp.send('Network.enable');
  let gotHello;
  const hello = new Promise((resolve) => { gotHello = resolve; });
  cdp.on('Network.eventSourceMessageReceived', ({ eventName }) => {
    current.sse[eventName] = (current.sse[eventName] ?? 0) + 1;
    if (eventName === 'hello') gotHello(true);
  });

  const answered = (path) => page.waitForResponse(
    (res) => new URL(res.url()).pathname === path && res.ok(),
    { timeout: READY_TIMEOUT_MS },
  );
  await Promise.all([
    answered('/api/board'),
    answered('/api/catchup'),
    page.goto(base.href, { timeout: READY_TIMEOUT_MS }),
  ]);
  await page.getByTestId('home-page').waitFor({ timeout: READY_TIMEOUT_MS });
  await page.waitForFunction(
    () => document.querySelector('[data-screen-loading], [data-home-block="loading"]') === null,
    undefined,
    { timeout: READY_TIMEOUT_MS },
  );
  // 没连上推送时页面改走 2 秒轮询，量到的就不是要量的东西
  if (!await Promise.race([hello, sleep(READY_TIMEOUT_MS).then(() => false)])) {
    throw new Error(`${READY_TIMEOUT_MS / 1000} 秒内没有收到推送的 hello 事件`);
  }
  const quietDeadline = Date.now() + QUIET_LIMIT_MS;
  while (Date.now() - lastRequestAt < QUIET_MS && Date.now() < quietDeadline) await sleep(100);

  current = phases.visible;
  await sleep(visibleSeconds * 1000);

  // 往返一次：浏览器此前发出的请求都已记进 visible
  await page.evaluate(() => document.visibilityState);
  current = phases.hidden;
  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' });
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => true });
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await sleep(hiddenSeconds * 1000);
  await page.evaluate(() => document.visibilityState);

  console.log(JSON.stringify(phases));
} finally {
  await browser.close();
}
