/**
 * 弹层宿主：按 app/registry 收到的 overlays 登记（每个 overlays 子目录的 index.ts）挂载 open: 'route' 的弹层
 *
 * 地址是 #<弹层 id>（例如 #models）时挂载对应弹层，叠在原画面上。
 * 弹层自己负责关闭（关闭即回到原画面）。以后详情侧栏等也用这里挂载。
 * 不变式：除 as const 外禁止一切类型断言。
 */

import { useEffect, useRef } from 'react';
import { getRegisteredOverlays } from './registry';
import { parseHash, useRouter } from './router';
import { LoadErrorBoundary } from './LoadError';
import type { OverlayDefinition } from '../define/define';

const OVERLAYS: readonly OverlayDefinition[] = getRegisteredOverlays();

/**
 * 最近点过的按钮或链接（#1298）。弹层按需加载以后，弹层自己记入口的监听（overlays/*\/opener.ts）要等弹层的代码
 * 下载完才挂上，第一次点击已经过去了；Safari 点按钮又不给它焦点，关掉后就没处可还。这里从启动就记，
 * 只认刚点下去的（地址栏直接打开弹层时，不去还很久以前点过的东西）。
 */
const RECENT_CLICK_MS = 1000;
let recentClick: { el: HTMLElement; at: number } | null = null;

/**
 * 点下的那个控件：按钮或链接；点的是工人行上的文字（名字、工单号，#1539）时，取这一行的「打开终端」按钮。
 * 行上的文字不能获焦，打开详情的点击又不给按钮焦点，关掉后焦点就没处还（只剩 body）；这一行唯一能获焦的是这个按钮。
 */
function clickedControl(target: EventTarget | null): HTMLElement | null {
  if (!(target instanceof Element)) return null;
  const control = target.closest('button, a[href], [role="button"]');
  if (control instanceof HTMLElement) return control;
  const termButton = target.closest('li.wr')?.querySelector('.wr-term-btn');
  return termButton instanceof HTMLElement ? termButton : null;
}

if (typeof window !== 'undefined') {
  window.addEventListener(
    'click',
    (event) => {
      const hit = clickedControl(event.target);
      if (hit) recentClick = { el: hit, at: performance.now() };
    },
    true,
  );
}

/** 能被当成「打开它的控件」的：按钮、链接、输入控件、可获焦的容器（tabindex="-1" 的 main 之类不算，#1539） */
const CONTROL_SELECTOR = 'button, a[href], input, select, textarea, [role="button"], [tabindex]:not([tabindex="-1"])';

/**
 * 托付的入口（#1661）：从「更多」面板这类临时层里打开弹层时，点的那一行随临时层一起卸掉，弹层关后没处可还。
 * 临时层在打开弹层前把它自己的入口（底部导航的「更多」）托付过来，弹层关后焦点回那里。只认刚托付的。
 */
let handedOpener: { el: HTMLElement; at: number } | null = null;

export function handOverlayOpener(el: HTMLElement | null): void {
  handedOpener = el ? { el, at: performance.now() } : null;
}

function takeHandedOpener(): HTMLElement | null {
  const handed = handedOpener;
  handedOpener = null;
  if (handed && handed.el.isConnected && performance.now() - handed.at <= RECENT_CLICK_MS) return handed.el;
  return null;
}

function openerCandidate(): HTMLElement | null {
  const handed = takeHandedOpener();
  if (handed) return handed;
  const active = document.activeElement;
  if (active instanceof HTMLElement && active !== document.body && active.matches(CONTROL_SELECTOR)) return active;
  if (recentClick && recentClick.el.isConnected && performance.now() - recentClick.at <= RECENT_CLICK_MS) return recentClick.el;
  return active instanceof HTMLElement ? active : null;
}

/**
 * 弹层请求关闭的事件名（detail 为弹层 id）。弹层不能引用 app/，所以它只发事件，
 * 由这里回到打开它的原画面。overlays/ 里写同一个名字（overlays/models/ModelsDialog.tsx）。
 */
export const OVERLAY_CLOSE_EVENT = 'ab-overlay-close';

/** 详情侧栏的弹层 id：任何画面地址带 detail= 都挂它 */
const DETAIL_OVERLAY_ID = 'detail';

/**
 * 地址若是「#<弹层 id>」且该弹层是 route 方式打开，返回弹层定义；
 * 任何画面的地址带 `detail=` 参数（例如 #w1?detail=task:t1）时，返回详情侧栏的定义；否则返回 null
 */
export function findRouteOverlay(
  hash: string,
  overlays: readonly OverlayDefinition[] = OVERLAYS,
): OverlayDefinition | null {
  const { path, query } = parseHash(hash);
  const segments = path.split('/').filter(Boolean);
  if (segments.length === 1) {
    const [head] = segments;
    const named = overlays.find((o) => o.open === 'route' && o.id === head);
    if (named) return named;
  }
  // 地址里带 detail=task:… / worker:… 时，不管在哪一页，都打开详情侧栏，叠在原画面上（B-shell-202）
  if (query.detail) {
    return overlays.find((o) => o.open === 'route' && o.id === DETAIL_OVERLAY_ID) ?? null;
  }
  return null;
}

export interface OverlayHostProps {
  hash: string;
}

export function OverlayHost({ hash }: OverlayHostProps) {
  const { navigateBack } = useRouter();
  const overlay = findRouteOverlay(hash);
  const openId = overlay?.id ?? null;
  // 换一个详情目标时重新挂载，让侧栏读新的地址
  const mountKey = `${overlay?.id ?? ''}:${parseHash(hash).query.detail ?? ''}`;

  // 弹层关掉后焦点回到打开它的那个按钮（B-shell-222）。弹层自己的焦点圈一挂上就把焦点拿走了，
  // 所以趁弹层刚要出现的这一次渲染，焦点还在按钮上时记下来。
  const openerRef = useRef<HTMLElement | null>(null);
  const lastOpenIdRef = useRef<string | null>(null);
  if (openId !== lastOpenIdRef.current) {
    if (openId !== null && lastOpenIdRef.current === null) {
      openerRef.current = openerCandidate();
    }
    lastOpenIdRef.current = openId;
  }

  useEffect(() => {
    if (openId !== null) return;
    const opener = openerRef.current;
    openerRef.current = null;
    if (opener && opener.isConnected && typeof opener.focus === 'function') opener.focus();
  }, [openId]);

  useEffect(() => {
    function handleClose(event: Event) {
      if (event instanceof CustomEvent && openId !== null && event.detail === openId) {
        navigateBack();
      }
    }
    window.addEventListener(OVERLAY_CLOSE_EVENT, handleClose);
    return () => window.removeEventListener(OVERLAY_CLOSE_EVENT, handleClose);
  }, [openId, navigateBack]);

  if (!overlay) return null;
  const Component = overlay.component;
  // 弹层的代码拿不到（404）时点「重试」（#1298）：弹层按需加载以后，失败结果记在弹层组件里（lazy-screen.tsx），
  // 光重置边界状态再渲染会把同一个异常再抛一次，所以和画面一样整页重来一次：地址不变（弹层仍是 #<id>），
  // 刷新前的草稿由 api/version 的 restoreReloadDrafts 放回去。
  const handleRetry = () => {
    if (typeof window !== 'undefined') window.location.reload();
  };
  return (
    <LoadErrorBoundary onRetry={handleRetry}>
      <Component key={mountKey} />
    </LoadErrorBoundary>
  );
}

export default OverlayHost;
