/**
 * 路由匹配与地址解析器
 *
 * 规范：用登记表生成路由；旧地址（#leads/<ws>、#inbox/<项>、#issues/<ws>/<进度>、#<ws>/<行> 等）
 * 都能打开对应画面；还没做的画面显示「这一页还在做」。
 * 拿掉的成果页（#2011）的旧地址改写成工单页「近 7 天关闭」，见 legacyRedirect。
 *
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import {
  createContext,
  useContext,
  useState,
  useEffect,
  useLayoutEffect,
  useCallback,
  useRef,
  type ReactNode,
  type ComponentType,
} from 'react';
import { getRegisteredOverlays, getRegisteredRoutes, type AppRoute } from './registry';
import type { ScreenId } from '../define/ids';
import { LoadErrorBoundary } from './LoadError';
import { setPageHash } from '../ui/pageHash';

export interface RouteMatchResult {
  routeId: ScreenId | string;
  params: Record<string, string>;
  component: ComponentType | null;
  title: string;
}

const HISTORY_INDEX_KEY = 'abIndex';

function readHistoryIndex(): number | null {
  if (typeof window === 'undefined') return null;
  const state: unknown = window.history.state;
  if (typeof state === 'object' && state !== null && HISTORY_INDEX_KEY in state) {
    const value = state[HISTORY_INDEX_KEY];
    if (typeof value === 'number') return value;
  }
  return null;
}

function writeHistoryIndex(index: number): void {
  const state: unknown = window.history.state;
  const kept = typeof state === 'object' && state !== null ? state : {};
  window.history.replaceState({ ...kept, [HISTORY_INDEX_KEY]: index }, '');
}

export function parseHash(hash: string): { path: string; query: Record<string, string> } {
  let raw = hash.startsWith('#') ? hash.slice(1) : hash;
  if (raw.startsWith('/')) {
    raw = raw.slice(1);
  }
  const [pathname, queryString] = raw.split('?');
  const query: Record<string, string> = {};
  if (queryString) {
    const sp = new URLSearchParams(queryString);
    sp.forEach((v, k) => {
      query[k] = v;
    });
  }
  return { path: pathname || '', query };
}

/** 地址只有一段、且那一段是 route 方式弹层的 id（#resources、#models）时，是弹层地址 */
export function isRouteOverlayHash(hash: string): boolean {
  const segments = parseHash(hash).path.split('/').filter(Boolean);
  if (segments.length !== 1) return false;
  return getRegisteredOverlays().some((o) => o.open === 'route' && o.id === segments[0]);
}

/**
 * 弹层叠在原画面上：弹层地址本身没有页，底下那页是上一个不是弹层的地址。
 * prevBase 是上一个非弹层地址（一开始没有时用 '#'，即首页）。
 */
export function underlyingHash(prevBase: string, hash: string): string {
  return isRouteOverlayHash(hash) ? prevBase : hash;
}

/**
 * 要改写地址的旧地址：成果页已拿掉（#2011），`#outcomes` 换成工单页「近 7 天关闭」
 * `#issues?closed=1`，`#outcomes/<ws>` 再带上这个项目 `#issues?p=<ws>&closed=1`（和工单页 hashFromFilters 一致）。
 * 工单页直接读地址栏取筛选，所以光在 resolveRoute 里映射不够，地址本身要改写。不是这类旧地址时返回 null。
 */
export function legacyRedirect(hash: string): string | null {
  const segments = parseHash(hash).path.split('/').filter(Boolean);
  if (segments[0] !== 'outcomes') return null;
  const ws = segments[1];
  return ws ? `#issues?p=${encodeURIComponent(decodeSegment(ws))}&closed=1` : '#issues?closed=1';
}

function decodeSegment(raw: string): string {
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}

/**
 * 兼容旧地址与新地址的标准映射表
 */
export function resolveRoute(hash: string, registeredRoutes: readonly AppRoute[]): RouteMatchResult {
  const parsed = parseHash(hash);
  const query = parsed.query;
  // 弹层地址和旧的 #projects 都不是页：按首页解析（底下那页由 RouterProvider 用 underlyingHash 决定）
  const path =
    isRouteOverlayHash(hash) || parsed.path.split('/').filter(Boolean).join('/') === 'projects'
      ? ''
      : parsed.path;
  const segments = path.split('/').filter(Boolean);
  const head = segments[0] || '';

  // 1. 尝试匹配已注册的动态路由规则
  for (const r of registeredRoutes) {
    if (typeof r.match === 'function') {
      const res = r.match(path);
      if (typeof res === 'object' && res !== null && res.matched) {
        const titleStr = typeof r.title === 'function' ? r.title(res.params) : r.title;
        return {
          routeId: r.id,
          params: { ...query, ...res.params },
          component: r.component,
          title: titleStr,
        };
      }
      if (res === true) {
        const titleStr = typeof r.title === 'function' ? r.title(query) : r.title;
        return {
          routeId: r.id,
          params: query,
          component: r.component,
          title: titleStr,
        };
      }
    }
  }

  // 2. 兼容旧地址解析规则
  // #leads/<ws> 或 #leads
  if (head === 'leads') {
    const ws = segments[1];
    if (ws) {
      return {
        routeId: 'workbench',
        params: { ...query, ws, project: ws },
        component: null,
        title: `领队工作台 · ${ws}`,
      };
    }
    return {
      routeId: 'leads',
      params: query,
      component: null,
      title: '领队列表',
    };
  }

  // #inbox/<item> 或 #inbox
  if (head === 'inbox') {
    const item = segments[1];
    return {
      routeId: 'inbox',
      params: item ? { ...query, item } : query,
      component: null,
      title: '待你决定',
    };
  }

  // #issues/<ws>/<progress> 或 #issues
  if (head === 'issues') {
    const ws = segments[1];
    const progress = segments[2];
    return {
      routeId: 'issues',
      params: { ...query, ...(ws ? { ws } : {}), ...(progress ? { progress } : {}) },
      component: null,
      title: '工单',
    };
  }

  // #ci
  if (head === 'ci') {
    return {
      routeId: 'ci',
      params: query,
      component: null,
      title: 'CI 队列',
    };
  }

  // #roles
  if (head === 'roles') {
    return {
      routeId: 'roles',
      params: query,
      component: null,
      title: '角色与模型',
    };
  }

  // #workbench
  if (head === 'workbench') {
    return {
      routeId: 'workbench',
      params: query,
      component: null,
      title: '领队工作台',
    };
  }

  // 空 / 根路径 -> 首页
  if (!head || head === 'home') {
    return {
      routeId: 'home',
      params: query,
      component: null,
      title: '首页',
    };
  }

  // 其它 #<ws>/<row> 或 #<ws> 匹配工作台或项目
  const ws = head;
  const row = segments[1];
  return {
    routeId: 'project',
    params: { ...query, ws, ...(row ? { row } : {}) },
    component: null,
    title: `项目 · ${ws}`,
  };
}

export interface RouterContextValue {
  hash: string;
  route: RouteMatchResult;
  navigate: (to: string) => void;
  navigateBack: () => void;
}

const RouterContext = createContext<RouterContextValue | null>(null);

export interface RouterProviderProps {
  children: ReactNode;
  initialHash?: string;
}

export function RouterProvider({ children, initialHash }: RouterProviderProps) {
  // hash 是地址栏的地址（弹层也在里面）；base 是底下那页的地址，只在地址不是弹层时更新
  const [nav, setNav] = useState<{ hash: string; base: string }>(() => {
    let start =
      initialHash !== undefined
        ? initialHash
        : typeof window !== 'undefined'
          ? window.location.hash || '#'
          : '#';
    // 直接打开要改写的旧地址：挂监听之前就改写地址栏，并直接从新地址起步。
    // location.replace 发出的 hashchange 可能早于下面挂监听，不能靠它。
    const redirected = legacyRedirect(start);
    if (redirected !== null) {
      if (initialHash === undefined && typeof window !== 'undefined') window.location.replace(redirected);
      start = redirected;
    }
    return { hash: start, base: underlyingHash('#', start) };
  });
  const hash = nav.hash;
  // 画面读底下那页的地址（弹层开着时地址栏不是它）。写在绘制前，画面不会先用错的地址渲染一帧。
  useLayoutEffect(() => {
    setPageHash(nav.base);
  }, [nav.base]);

  // 浏览器历史里当前这一条是看板内的第几条（0 = 进看板时的第一条）。Esc 只在能退的时候才后退，
  // 退到头了就留在原地，不跳出看板（B-shell-218、B-shell-225、B-shell-9505）。
  // 序号记在每条历史自己的 state 里，所以浏览器的前进后退、刷新都算得对。
  const historyIndexRef = useRef<number>(readHistoryIndex() ?? 0);
  // 已调 history.back()、还没落地。后退另排一拍才生效，主线程忙时后面排队的 Esc 会在落地前处理，
  // 那时序号还是旧的，再退一次就退了两层、可能跳出看板（#2168）。落地时浏览器同步发 popstate，在那里清掉。
  const backPendingRef = useRef(false);

  useEffect(() => {
    if (typeof window === 'undefined') return;
    if (readHistoryIndex() === null) writeHistoryIndex(historyIndexRef.current);
    function handleHashChange() {
      // 进看板以后才走到要改写的旧地址（点了旧书签、手改地址）：替换掉这一条历史再走，
      // 后退回到改写之前那一页。替换后的新地址会再发一次 hashchange，序号在那时记。
      const redirected = legacyRedirect(window.location.hash || '#');
      if (redirected !== null) {
        window.location.replace(redirected);
        return;
      }
      const known = readHistoryIndex();
      if (known === null) {
        // 新的一条（点链接、改地址）：序号是上一条加一
        historyIndexRef.current += 1;
        writeHistoryIndex(historyIndexRef.current);
      } else {
        historyIndexRef.current = known;
      }
      const next = window.location.hash || '#';
      setNav((prev) => ({ hash: next, base: underlyingHash(prev.base, next) }));
    }

    // 片段导航（点链接、改 location.hash）也发 popstate，但它是在导航那一刻同步发的：切页早于 Esc 时
    // 不会误清；后退未落地时又有代码改地址，提前清掉也只是退回没有标记时的判断，标记不会卡住。
    // 跨页后退再从往返缓存回来时 popstate 不发，用 pageshow 兜底。
    function clearBackPending() {
      backPendingRef.current = false;
    }

    window.addEventListener('hashchange', handleHashChange);
    window.addEventListener('popstate', clearBackPending);
    window.addEventListener('pageshow', clearBackPending);
    return () => {
      window.removeEventListener('hashchange', handleHashChange);
      window.removeEventListener('popstate', clearBackPending);
      window.removeEventListener('pageshow', clearBackPending);
    };
  }, []);

  const navigate = useCallback((to: string) => {
    const asked = to.startsWith('#') ? to : `#${to}`;
    const formatted = legacyRedirect(asked) ?? asked;
    if (typeof window !== 'undefined') {
      window.location.hash = formatted;
    }
    setNav((prev) => ({ hash: formatted, base: underlyingHash(prev.base, formatted) }));
  }, []);

  const navigateBack = useCallback(() => {
    if (typeof window === 'undefined') return;
    // 上一次后退还没落地：这次不再退，一次 Esc 序列只退一层（#2168）
    if (backPendingRef.current) return;
    // 直接读浏览器当前这一条的序号。读不到说明是新压的一条、hashchange 还没处理（ref 还是上一条的），
    // 序号按上一条加一算（#2168）。改筛选等 replaceState 都保留 state，不会把序号擦掉。
    const index = readHistoryIndex() ?? historyIndexRef.current + 1;
    if (index > 0) {
      backPendingRef.current = true;
      window.history.back();
      return;
    }
    // 已经是进看板的第一条：不在首页就回首页，已在首页不动作。
    // 读地址栏而不是 React 里的 hash：后退之后、hashchange 之前再按 Esc，React 里还是旧地址（#2168）。
    const current = window.location.hash;
    if (current !== '#' && current !== '#/' && current !== '') {
      navigate('#');
    }
  }, [navigate]);

  const registeredRoutes = getRegisteredRoutes();
  const currentRoute = resolveRoute(nav.base, registeredRoutes);

  return (
    <RouterContext.Provider value={{ hash, route: currentRoute, navigate, navigateBack }}>
      {children}
    </RouterContext.Provider>
  );
}

export function useRouter(): RouterContextValue {
  const ctx = useContext(RouterContext);
  if (!ctx) {
    const fallback = resolveRoute('#', []);
    return {
      hash: '#',
      route: fallback,
      navigate: () => {},
      navigateBack: () => {},
    };
  }
  return ctx;
}

/**
 * 还没做的画面显示「这一页还在做」
 */
export function ScreenPlaceholder({ title }: { title: string }) {
  return (
    <div data-placeholder="screen-under-construction" aria-label={title} className="card shell-note">
      {/* 页名只写在顶栏；正文不再重复一遍（B-shell-128） */}
      <p className="shell-note__meta">这一页还在做</p>
    </div>
  );
}

/**
 * 画面代码还在下载时的占位（#1244）：外壳、顶栏、左栏都照常在，主区位置先立一个盒子，
 * 加载完就地换成画面，不闪白屏。不写「这一页还在做」：那是还没做的画面的说法。
 *
 * 占位是主区里一个撑满可用高度的块（`flex: 1`），和外壳主区的排法一致，
 * 所以从占位换到画面时主区的位置与栏宽都不动。不写死高度：宽屏主区的高度由内容定，
 * 写死一个数只会在换屏时跳一下。
 *
 * 占位本身在 lazy-screen.tsx（`ScreenLoading`）：画面组件就是它加载的，不再套 Suspense。
 */

export function RouteRenderer() {
  const { route } = useRouter();
  const Component = route.component;

  // 画面代码拿不到（404）时点「重试」（#1244）。懒加载的失败结果记在画面组件里（lazy-screen.tsx），
  // 光重置边界状态再渲染会把同一个异常再抛一次，所以这里整页重来一次：地址不变，
  // 刷新前的草稿由 api/version 的 restoreReloadDrafts 放回去（B-shell-305）。
  const handleRetry = () => {
    if (typeof window !== 'undefined') window.location.reload();
  };

  return (
    <LoadErrorBoundary onRetry={handleRetry}>
      {Component ? <Component /> : <ScreenPlaceholder title={route.title} />}
    </LoadErrorBoundary>
  );
}

export default RouterProvider;
