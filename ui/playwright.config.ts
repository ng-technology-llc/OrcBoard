import { defineConfig } from '@playwright/test';
import type { PlaywrightTestConfig, Project } from '@playwright/test';

/** 命令行上点名了 real project（`--project=real` 或 `--project real`）。 */
const realOnCommandLine = (): boolean =>
  process.argv.some(
    (arg, i, arr) =>
      arg === '--project=real' ||
      arg.startsWith('--project=real') ||
      (arg === '--project' && arr[i + 1] === 'real'),
  );

/**
 * 这次要不要登记 real project。
 *
 * Playwright 会把这份配置求值两次以上：主进程一次，每个 worker 进程（fork 出来的）又一次。
 * worker 的 process.argv 里没有命令行参数（实测是空数组），所以只看 argv 时主进程登记了 real、
 * worker 里没有，real 的用例在 worker 里一律报 `Project "real" not found in the worker process`，
 * 0 毫秒就结束——#950 的真后台用例在 CI 上因此从来没真跑过（#1206）。
 *
 * 判断只在主进程做完，结论写进环境变量；worker 继承环境变量，两边看到同一份 projects。
 */
function isRealRequested(): boolean {
  if (
    process.env.PLAYWRIGHT_REAL === '1' ||
    process.env.IS_FULL === 'true' ||
    process.env.NIGHTLY === '1'
  ) {
    return true;
  }
  if (!realOnCommandLine()) return false;
  // 主进程看到命令行参数后记进环境变量，fork 出来的 worker 才看得见。
  process.env.PLAYWRIGHT_REAL = '1';
  return true;
}

const chromeProject: Project = {
  name: 'chrome',
  use: {
    ...(process.env.CHROME_PATH
      ? { launchOptions: { executablePath: process.env.CHROME_PATH } }
      : { channel: 'chrome' }),
    viewport: { width: 1440, height: 900 },
  },
  testIgnore: ['**/real/**/*.e2e.ts', '**/real.e2e.ts'],
};

const webkit390Project: Project = {
  name: 'webkit-390',
  use: {
    browserName: 'webkit',
    viewport: { width: 390, height: 844 },
    isMobile: true,
    hasTouch: true,
  },
  testIgnore: ['**/real/**/*.e2e.ts', '**/real.e2e.ts'],
};

/**
 * 真后台 project。
 *
 * #1206 的两条 CI 约束：
 * - workers: 1。每个用例文件都起一份真的夹具实例（拷夹具世界 + `orcboard ui-build`，
 *   后者会按 lock hash 准备一份依赖缓存）。四份并行时它们同时往同一个依赖缓存目录 `npm ci`，
 *   会互相踩：CI 上实测 6 条报 `Could not resolve 'vite'` / `Cannot find package 'vite'`。
 * - timeout 放宽到 5 分钟。起实例在冷缓存的 CI 上要两分多钟，默认的 30 秒 hook 上限不够。
 *   这里只影响不需等时间的总上限，不改变任何断言的判定方式。
 */
const realProject: Project = {
  name: 'real',
  workers: 1,
  timeout: 300 * 1000,
  use: {
    ...(process.env.CHROME_PATH
      ? { launchOptions: { executablePath: process.env.CHROME_PATH } }
      : { channel: 'chrome' }),
    viewport: { width: 1440, height: 900 },
  },
  testMatch: ['**/ui/e2e/real/**/*.e2e.ts', '**/e2e/real/**/*.e2e.ts', '**/real.e2e.ts'],
};

export const allProjects: Project[] = [chromeProject, webkit390Project, realProject];

const playwrightPort = process.env.PLAYWRIGHT_PORT || '5173';

const config: PlaywrightTestConfig = defineConfig({
  testMatch: [
    'ui/e2e/**/*.e2e.ts',
    'ui/src/**/*.e2e.ts',
    'e2e/**/*.e2e.ts',
    'src/**/*.e2e.ts',
  ],
  fullyParallel: true,
  forbidOnly: Boolean(process.env.CI),
  retries: process.env.CI ? 1 : 0,
  workers: process.env.CI ? 4 : 2,
  use: {
    baseURL: `http://127.0.0.1:${playwrightPort}`,
    trace: 'on-first-retry',
  },
  webServer: {
    command: `npx vite --host 127.0.0.1 --port ${playwrightPort}`,
    url: `http://127.0.0.1:${playwrightPort}`,
    reuseExistingServer: !process.env.CI,
    timeout: 120 * 1000,
  },
  outputDir: '.reports/test-results',
  reporter: [
    ['list'],
    ['json', { outputFile: '.reports/playwright.json' }],
    // 重试后才过的用例单独列出来（CI 保留 retries: 1，不列就看不见）
    ['./scripts/flaky-report.mjs'],
  ],
  projects: isRealRequested() ? allProjects : [chromeProject, webkit390Project],
});

export default config;
