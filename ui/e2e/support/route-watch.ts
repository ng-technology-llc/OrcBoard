import type { Page } from '@playwright/test';
import { globToRegExp } from './strict-state';
import type { StrictViolation } from './strict-state';

/**
 * 记下每一页登记过的路由，好让 mockBoard 认出它之前手写的 /api/* 路由（#1916，E2·共因 1）：
 * Playwright 后登记的路由先跑，mockBoard 的 `**\/api/**` 接住一切（只把 mockEndpoint 登记过的交出去），
 * 所以在它之前手写的 /api/* 路由永远轮不到，是死代码。
 * 判在请求到达 mockBoard 时：这个请求真由 mockBoard 回了，而更早手写的某条路由接得住它，那条就是死的。
 * 同一页重复搭场景（先手写、再 mockBoard、再手写同一地址）时后一条照常先接，请求到不了 mockBoard，不误报；
 * unroute 掉的不再算。
 * fixtures.ts 的 test 在用例开始前装上 watchRoutes；不用那个 test 的页面没有记录，也就不报。
 */
type RoutePattern = Parameters<Page['route']>[0];

interface RouteLog {
  /** 按登记先后；internal 是 mockBoard、mockEndpoint 自己登记的 */
  routes: Array<{ pattern: RoutePattern; internal: boolean }>;
  /** 大于 0 时正在登记支架自己的路由 */
  internalDepth: number;
  watched: boolean;
}

const routeLogs = new WeakMap<Page, RouteLog>();

function routeLog(page: Page): RouteLog {
  let log = routeLogs.get(page);
  if (!log) {
    log = { routes: [], internalDepth: 0, watched: false };
    routeLogs.set(page, log);
  }
  return log;
}

/** 包一层 page.route：先记下登记的地址写法，登记本身原样交给 Playwright */
export function watchRoutes(page: Page): void {
  const log = routeLog(page);
  if (log.watched) return;
  log.watched = true;
  const original = page.route.bind(page);
  const originalUnroute = page.unroute.bind(page);
  const watched: Page['route'] = (url, handler, options) => {
    log.routes.push({ pattern: url, internal: log.internalDepth > 0 });
    return original(url, handler, options);
  };
  const unwatched: Page['unroute'] = (url, handler) => {
    log.routes = log.routes.filter((r) => !samePattern(r.pattern, url));
    return originalUnroute(url, handler);
  };
  Object.assign(page, { route: watched, unroute: unwatched });
}

function samePattern(a: RoutePattern, b: RoutePattern): boolean {
  if (a instanceof RegExp && b instanceof RegExp) return a.source === b.source && a.flags === b.flags;
  return a === b;
}

/** 支架自己登记路由：不算手写 */
export async function internalRoute(page: Page, ...args: Parameters<Page['route']>): Promise<void> {
  const log = routeLog(page);
  log.internalDepth += 1;
  let pending: Promise<unknown>;
  try {
    pending = page.route(...args);
  } finally {
    log.internalDepth -= 1;
  }
  await pending;
}

/** 这条手写路由接不接得住 url（字符串按 Playwright 的通配，/ 开头的按同源地址比） */
function patternMatches(pattern: RoutePattern, url: string): boolean {
  try {
    if (typeof pattern === 'string') {
      const glob = pattern.startsWith('/') ? new URL(url).origin + pattern : pattern;
      return globToRegExp(glob).test(url);
    }
    if (pattern instanceof RegExp) return new RegExp(pattern.source, pattern.flags.replace('g', '')).test(url);
    if (typeof pattern === 'function') return pattern(new URL(url)) === true;
    return pattern.test(url);
  } catch {
    return false;
  }
}

function deadRouteViolation(pattern: RoutePattern): StrictViolation {
  return {
    kind: '死路由',
    detail: `mockBoard 之前手写的路由 ${String(pattern)} 永远轮不到：mockBoard 后登记、先接住 /api/*（改成 mockEndpoint，或挪到 mockBoard 之后）`,
  };
}

/**
 * mockBoard 登记时调：取下这一刻之前手写的路由；请求由 mockBoard 回的时候拿地址去试，
 * 接得住的那几条记成死路由。
 */
export function deadRoutesBefore(page: Page): (url: string) => StrictViolation[] {
  const earlier = routeLog(page).routes.filter((r) => !r.internal);
  return (url) =>
    earlier
      .filter((r) => routeLog(page).routes.includes(r) && patternMatches(r.pattern, url))
      .map((r) => deadRouteViolation(r.pattern));
}
