/**
 * 页面填外壳窄屏顶栏的位置（#1646，样稿 A 的聊天页页头）。
 *
 * 外壳顶栏（app/TopBar.tsx）和页面是兄弟：页面的状态（比如面板开没开）留在页面里，页面用 TopBarFill 把内容经 portal
 * 画进顶栏中间和右边那两个位置。顶栏把两个位置的节点交给 setCenterNode / setEndNode，读 isCenterFilled 决定
 * 要不要画默认的页名和心跳。放在 ui/ 这一层，外壳和页面都能引用（层级 app → screens → … → ui）。
 *
 * 一次只会有一个页面在填（手机聊天页）；计数只是防挂载、卸载交错时漏掉一次。
 * 不变式：除 as const 外禁止一切类型断言。
 */

import { useLayoutEffect, useSyncExternalStore, type ReactNode } from 'react';
import { createPortal } from 'react-dom';

type FillSlot = 'center' | 'end';
const slotNodes: Record<FillSlot, HTMLElement | null> = { center: null, end: null };
let centerFills = 0;
let slotVersion = 0;
const slotListeners = new Set<() => void>();

function slotChanged(): void {
  slotVersion += 1;
  for (const listener of slotListeners) listener();
}

function subscribeSlots(listener: () => void): () => void {
  slotListeners.add(listener);
  return () => {
    slotListeners.delete(listener);
  };
}

function slotSnapshot(): number {
  return slotVersion;
}

/** 顶栏中间位置节点的 ref：函数固定不变，React 只在节点真换了时才调它 */
export function setCenterNode(el: HTMLElement | null): void {
  if (slotNodes.center === el) return;
  slotNodes.center = el;
  slotChanged();
}

/** 顶栏右边位置节点的 ref */
export function setEndNode(el: HTMLElement | null): void {
  if (slotNodes.end === el) return;
  slotNodes.end = el;
  slotChanged();
}

/** 中间位置现在有没有页面在填 */
export function isCenterFilled(): boolean {
  return centerFills > 0;
}

/** 位置节点或填的情况一变就重画（顶栏和 TopBarFill 都用） */
export function useTopBarSlots(): void {
  useSyncExternalStore(subscribeSlots, slotSnapshot, slotSnapshot);
}

export interface TopBarFillProps {
  /** 画进中间位置，代替默认的页名和心跳；里面要自己带页名（data-page-title） */
  center: ReactNode;
  /** 画进右边那个 44 的位置 */
  end?: ReactNode;
}

/**
 * 页面把自己的页头内容画进外壳窄屏顶栏。宽屏顶栏没有这两个位置，什么也不画。
 * 中间填了，顶栏就是这一页的页头（工作台上带 `lp-bench-head`，键盘弹起时收起）。
 */
export function TopBarFill({ center, end }: TopBarFillProps) {
  useTopBarSlots();
  useLayoutEffect(() => {
    centerFills += 1;
    slotChanged();
    return () => {
      centerFills -= 1;
      slotChanged();
    };
  }, []);
  return (
    <>
      {slotNodes.center ? createPortal(center, slotNodes.center) : null}
      {end && slotNodes.end ? createPortal(end, slotNodes.end) : null}
    </>
  );
}
