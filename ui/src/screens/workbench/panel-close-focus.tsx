/**
 * 面板关上后焦点没处去时还给页头的「工人和需求」按钮（#1773）。
 * 面板关时把焦点还给打开它的按钮（ui/SideSheet、ui/Sheet）；进页面时按默认或本机记录开着的面板没有打开它的按钮，
 * 焦点在面板里关掉（Esc、关闭键）后就掉到页首。工作台根在面板自己还完焦点之后（子层效果先跑）看一眼：
 * 关之前焦点在面板里、关之后焦点落在页首（body）或已不在页面上的节点上，就放到按钮上；焦点已被放到别处（比如发送框）不动。
 * 不变式：除 as const 外没有类型断言。
 */

import { useCallback, useEffect, useRef } from 'react';
import type { RefObject } from 'react';

/**
 * 返回一个函数，面板要求关上（onOpenChange(false)）时先调它，记下那一刻焦点在不在面板里。
 * panelRef 是面板外层；盖在内容上的面板经传送门画在别处，再按面板根的类名 sheetClass 认。
 */
export function usePanelCloseFocus(
  open: boolean,
  panelRef: RefObject<HTMLDivElement | null>,
  buttonRef: RefObject<HTMLButtonElement | null>,
  sheetClass: string,
): () => void {
  const focusWasInside = useRef(false);
  const noteClosing = useCallback(() => {
    const active = document.activeElement;
    const panel = panelRef.current;
    focusWasInside.current = (panel !== null && panel.contains(active)) || active?.closest(`.${sheetClass}`) != null;
  }, [panelRef, sheetClass]);
  useEffect(() => {
    if (open || !focusWasInside.current) return;
    focusWasInside.current = false;
    const active = document.activeElement;
    if (active === null || active === document.body || !active.isConnected) buttonRef.current?.focus({ preventScroll: true });
  }, [open, buttonRef]);
  return noteClosing;
}
