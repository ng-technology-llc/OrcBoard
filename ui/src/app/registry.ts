import type { ComponentType } from 'react';
import type { ScreenDefinition, OverlayDefinition } from '../define/define';
import { OVERLAY_IDS, type OverlayId } from '../define/ids';
import { lazyScreen } from './lazy-screen';

/**
 * 登记表只收定义（#1244）：这里 eager 收的是那 9 个很小的定义模块，画面文件本身不在首屏那一批里。
 * 画面的 index.ts 导出 `loadScreen`（动态 import），登记时在这里换成 `lazyScreen(loadScreen)`，
 * 不走 React.lazy 的 Suspense（见 app/lazy-screen.tsx）。
 */
const screenModules: Record<string, unknown> = import.meta.glob('../screens/*/index.ts', {
  eager: true,
});

/**
 * 弹层同样按需加载（#1298）：三个弹层合起来近 200 KB 源码，原来随入口一起下载，工作台首屏因此超预算。
 * 这里只收「目录名 → 加载函数」，弹层第一次打开时才下载它的 index.ts。
 * 弹层 id 就是目录名（define/registry.test.ts 守着）；按需加载的弹层都是 `open: 'route'`（#<id> 打开）。
 */
const lazyOverlayLoaders: Record<string, () => Promise<unknown>> = import.meta.glob('../overlays/*/index.ts');

function isObject(val: unknown): val is Record<string, unknown> {
  return typeof val === 'object' && val !== null;
}

/**
 * 画面的 `component` 可以是 `React.lazy` 的占位对象（带 `$$typeof`）：登记时会换成 `lazyScreen(loadScreen)`，
 * 占位本身不会被渲染。覆盖层不走这条路，仍只收函数。
 */
function isScreenComponent(val: unknown): boolean {
  return typeof val === 'function' || (isObject(val) && typeof val.$$typeof === 'symbol');
}

function isScreenDefinition(val: unknown): val is ScreenDefinition {
  if (!isObject(val)) return false;
  return (
    typeof val.id === 'string' &&
    (typeof val.match === 'function' || isObject(val.match)) &&
    (typeof val.title === 'string' || typeof val.title === 'function') &&
    Array.isArray(val.examples) &&
    isScreenComponent(val.component)
  );
}

type LoadScreen = () => Promise<{ default: ComponentType }>;

function isLoadScreen(val: unknown): val is LoadScreen {
  return typeof val === 'function';
}

function isOverlayDefinition(val: unknown): val is OverlayDefinition {
  if (!isObject(val)) return false;
  return (
    typeof val.id === 'string' &&
    (val.open === 'route' || val.open === 'command') &&
    typeof val.component === 'function'
  );
}

/** 同一个模块每次登记都得到同一份定义（同一个 lazy 组件），免得每次取登记表都换组件、整页重挂载 */
const withLoader = new WeakMap<object, ScreenDefinition>();

function extractScreen(mod: unknown): ScreenDefinition | null {
  if (isScreenDefinition(mod)) {
    return mod;
  }
  if (isObject(mod) && isScreenDefinition(mod.default)) {
    const cached = withLoader.get(mod);
    if (cached) return cached;
    const def = isLoadScreen(mod.loadScreen)
      ? Object.freeze({ ...mod.default, component: lazyScreen(mod.loadScreen) })
      : mod.default;
    withLoader.set(mod, def);
    return def;
  }
  return null;
}

function extractOverlay(mod: unknown): OverlayDefinition | null {
  if (isOverlayDefinition(mod)) {
    return mod;
  }
  if (isObject(mod) && isOverlayDefinition(mod.default)) {
    return mod.default;
  }
  return null;
}

function isOverlayId(val: string): val is OverlayId {
  return OVERLAY_IDS.some((id) => id === val);
}

const OVERLAY_DIR = /\/overlays\/([^/]+)\/index\.ts$/;

function isComponentType(val: unknown): val is ComponentType {
  return typeof val === 'function';
}

/**
 * 加载弹层的 index.ts，取出登记里的 component。拿不到、或定义里的 id、open 和登记的（目录名、route）对不上，
 * 就抛出，由弹层外层的 LoadErrorBoundary 接住（define/registry.test.ts 原来守的「id 等于目录名」现在由这里守）。
 */
async function loadOverlayComponent(load: () => Promise<unknown>, id: OverlayId): Promise<{ default: ComponentType }> {
  const def = extractOverlay(await load());
  if (!def) throw new Error(`弹层 ${id} 的 index.ts 没有导出弹层定义`);
  if (def.id !== id) throw new Error(`弹层定义的 id「${def.id}」与目录名「${id}」不一致`);
  if (def.open !== 'route') throw new Error(`弹层 ${id} 的 open 是「${def.open}」，按需加载的弹层只支持 'route'`);
  return { default: def.component };
}

/**
 * 按需加载的弹层登记：id 取目录名，component 第一次渲染时才下载。
 * 下载期间不画占位（弹层叠在原画面上，原画面不动）。
 */
export function collectLazyOverlays(
  loaders: Record<string, () => Promise<unknown>> = lazyOverlayLoaders,
): OverlayDefinition[] {
  const list: OverlayDefinition[] = [];
  for (const path of Object.keys(loaders).sort()) {
    const dir = OVERLAY_DIR.exec(path)?.[1];
    const load = loaders[path];
    if (!dir || !load || !isOverlayId(dir)) continue;
    const component: unknown = lazyScreen(() => loadOverlayComponent(load, dir), { placeholder: null, sync: true });
    if (!isComponentType(component)) continue;
    list.push({ id: dir, open: 'route', component });
  }
  return list;
}

export function collectScreens(
  modules: Record<string, unknown> = screenModules,
): ScreenDefinition[] {
  const list: ScreenDefinition[] = [];
  const paths = Object.keys(modules).sort();
  for (const path of paths) {
    const item = extractScreen(modules[path]);
    if (item) {
      list.push(item);
    }
  }
  return list;
}

export function collectOverlays(modules: Record<string, unknown>): OverlayDefinition[] {
  const list: OverlayDefinition[] = [];
  const paths = Object.keys(modules).sort();
  for (const path of paths) {
    const item = extractOverlay(modules[path]);
    if (item) {
      list.push(item);
    }
  }
  return list;
}

export function getScreenPriority(screen: ScreenDefinition): number {
  if (typeof screen.match === 'function') {
    return 0;
  }
  if (isObject(screen.match)) {
    if (screen.match.isFallback) {
      return -1000;
    }
    if (typeof screen.match.priority === 'number') {
      return screen.match.priority;
    }
  }
  return 0;
}

export function sortScreensByPriority(screens: readonly ScreenDefinition[]): ScreenDefinition[] {
  return [...screens].sort((a, b) => {
    const pa = getScreenPriority(a);
    const pb = getScreenPriority(b);
    return pb - pa;
  });
}

export interface AppRoute {
  id: string;
  screen: ScreenDefinition;
  match: ScreenDefinition['match'];
  title: ScreenDefinition['title'];
  component: ScreenDefinition['component'];
  aside?: ScreenDefinition['aside'];
  priority: number;
  isFallback: boolean;
}

export function screensToRoutes(screens: readonly ScreenDefinition[]): AppRoute[] {
  const sorted = sortScreensByPriority(screens);
  return sorted.map((screen) => {
    const isFallback = isObject(screen.match) && Boolean(screen.match.isFallback);
    return {
      id: screen.id,
      screen,
      match: screen.match,
      title: screen.title,
      component: screen.component,
      aside: screen.aside,
      priority: getScreenPriority(screen),
      isFallback,
    };
  });
}

export function getRegisteredScreens(): ScreenDefinition[] {
  return collectScreens();
}

const registeredOverlays: OverlayDefinition[] = collectLazyOverlays();

export function getRegisteredOverlays(): OverlayDefinition[] {
  return registeredOverlays;
}

export function getRegisteredRoutes(): AppRoute[] {
  return screensToRoutes(getRegisteredScreens());
}
