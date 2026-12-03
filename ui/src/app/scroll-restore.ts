/**
 * 整页刷新后恢复滚动的距离（B-shell-9511；设计 V1b：展开状态和各栏滚动位置存 sessionStorage，整页刷新后恢复）
 *
 * 宽屏滚的是整页（`document.scrollingElement`），窄屏滚的是主区（`#main-content`），两个都记、都恢复。
 * 位置按地址的路径部分存，换到别的页面再回来也认得；查询串（筛选）变了照样恢复。
 * 刷新后内容（工单列表之类）还没画出来时滚动距离会被浏览器压回 0，
 * 所以按帧重试，直到两处都到位、用户自己滚了、或过了上限（上限只是等待上限，不参与判断）。
 *
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import { useEffect, useRef } from 'react';

/** 与旧页面一致：会话级存储，关掉标签页就没用了 */
const SCROLL_KEY = 'orcboard.scrollPos';

/** 等待内容长到够高就该停下的上限；机器快慢不影响结论，只在极慢时才用满 */
const RESTORE_CEILING_MS = 10_000;

/** 到位判定与写入之间的余量：浏览器会按内容高度取整钳住，差几个像素不算没到位 */
const TOLERANCE_PX = 2;

export interface ScrollPosition {
  /** 地址的路径部分，不含查询串 */
  readonly path: string;
  /** 整页滚动的距离（宽屏） */
  readonly page: number;
  /** 主区滚动的距离（窄屏） */
  readonly main: number;
}

/** 地址的路径部分：`#issues?p=w1` 与 `#issues` 是同一页 */
export function pathOf(hash: string): string {
  const raw = hash.startsWith('#') ? hash.slice(1) : hash;
  return raw.split('?')[0] ?? '';
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function sessionStore(): Storage | null {
  try {
    if (typeof window !== 'undefined' && window.sessionStorage) return window.sessionStorage;
  } catch {
    // 沙箱或隐私限制
  }
  return null;
}

export function parseScrollPosition(raw: string | null): ScrollPosition | null {
  if (!raw) return null;
  try {
    const parsed: unknown = JSON.parse(raw);
    if (!isRecord(parsed)) return null;
    const { path, page, main } = parsed;
    if (typeof path !== 'string' || typeof page !== 'number' || typeof main !== 'number') return null;
    if (!Number.isFinite(page) || !Number.isFinite(main)) return null;
    return { path, page: Math.max(0, page), main: Math.max(0, main) };
  } catch {
    return null;
  }
}

export function readScrollPosition(): ScrollPosition | null {
  return parseScrollPosition(sessionStore()?.getItem(SCROLL_KEY) ?? null);
}

export function writeScrollPosition(value: ScrollPosition): void {
  try {
    sessionStore()?.setItem(SCROLL_KEY, JSON.stringify(value));
  } catch {
    // 空间满或禁用
  }
}

function mainElement(): HTMLElement | null {
  return typeof document === 'undefined' ? null : document.getElementById('main-content');
}

function pageElement(): Element | null {
  return typeof document === 'undefined' ? null : document.scrollingElement;
}

/** 记下此刻两处的滚动距离 */
export function snapshotScroll(path: string): ScrollPosition {
  return {
    path,
    page: Math.round(pageElement()?.scrollTop ?? 0),
    main: Math.round(mainElement()?.scrollTop ?? 0),
  };
}

function reached(el: Element | null, target: number): boolean {
  if (target <= 0 || el === null) return true;
  return el.scrollTop >= target - TOLERANCE_PX;
}

function seek(el: Element | null, target: number): void {
  if (target <= 0 || el === null) return;
  if (el.scrollTop >= target - TOLERANCE_PX) return;
  el.scrollTop = target;
}

/**
 * 挂在 Shell 上：滚动时把位置写进会话存储，整页刷新后（同一路径）恢复。
 * 恢复期间用户自己滚动就放弃，不抢滚动。
 */
export function useScrollRestore(hash: string): void {
  const pathRef = useRef<string>(pathOf(hash));
  pathRef.current = pathOf(hash);
  // 恢复过程中不写回：程序设 scrollTop 也会发滚事件，早先的 0 会把记下的位置冲掉
  const restoringRef = useRef<boolean>(false);

  // 保存：滚动时按帧节流写一次；真离开页面前再写一次（刷新那一瞬的滚动事件未必派发得出来）
  useEffect(() => {
    let frame = 0;
    const save = (): void => {
      if (restoringRef.current) return;
      writeScrollPosition(snapshotScroll(pathRef.current));
    };
    const schedule = (): void => {
      if (frame !== 0) return;
      frame = requestAnimationFrame(() => {
        frame = 0;
        save();
      });
    };
    window.addEventListener('scroll', schedule, { capture: true, passive: true });
    window.addEventListener('pagehide', save);
    window.addEventListener('beforeunload', save);
    return () => {
      if (frame !== 0) cancelAnimationFrame(frame);
      window.removeEventListener('scroll', schedule, { capture: true });
      window.removeEventListener('pagehide', save);
      window.removeEventListener('beforeunload', save);
    };
  }, []);

  // 恢复：只在整页加载时做一次，之后地址怎么换都不再抢滚动
  useEffect(() => {
    const saved = readScrollPosition();
    if (!saved || saved.path !== pathOf(window.location.hash)) return undefined;
    if (saved.page <= 0 && saved.main <= 0) return undefined;

    let stopped = false;
    const startedAt = Date.now();
    restoringRef.current = true;

    const stop = (): void => {
      stopped = true;
      restoringRef.current = false;
    };
    const attempt = (): void => {
      if (stopped) return;
      seek(pageElement(), saved.page);
      seek(mainElement(), saved.main);
      if (reached(pageElement(), saved.page) && reached(mainElement(), saved.main)) {
        stop();
        return;
      }
      if (Date.now() - startedAt > RESTORE_CEILING_MS) {
        stop();
        return;
      }
      requestAnimationFrame(attempt);
    };

    window.addEventListener('wheel', stop, { passive: true });
    window.addEventListener('touchstart', stop, { passive: true });
    requestAnimationFrame(attempt);

    return () => {
      stop();
      window.removeEventListener('wheel', stop);
      window.removeEventListener('touchstart', stop);
    };
  }, []);
}

export default useScrollRestore;
