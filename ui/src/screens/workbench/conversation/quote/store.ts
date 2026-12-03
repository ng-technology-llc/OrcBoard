/**
 * 引用状态：每个领队窗格最多一条正等着发的引用；选字弹出的「引用」按钮；点「回复」后要把焦点交给发送框、Esc 时再还回去。
 * 引用文字跟草稿存在一起（api/drafts），刷新后还在；从哪条消息引的只在内存里。
 * 时间线（回复按钮、跳回原消息）、发送框（引用片段）、选字浮层三处共用。不变式：没有类型断言（as const 除外）。
 */

import { useSyncExternalStore } from 'react';
import { getQuote, setQuote } from '../../../../api/drafts';
import { clipQuote } from './format';

export interface PaneQuote {
  text: string;
  /** 引的是哪条消息（点「回复」时有；刷新后没有） */
  originId: string | null;
}

export interface SelectionPop {
  text: string;
  /** 浮层锚点：选区末尾的位置（视口坐标） */
  x: number;
  y: number;
}

const quotes = new Map<string, PaneQuote | null>();
let version = 0;
const listeners = new Set<() => void>();
let popover: SelectionPop | null = null;
let focusCompose: (() => void) | null = null;

function emit(): void {
  version += 1;
  for (const l of listeners) l();
}

function subscribe(l: () => void): () => void {
  listeners.add(l);
  return () => {
    listeners.delete(l);
  };
}

export function quoteOf(pane: string): PaneQuote | null {
  if (!pane) return null;
  if (!quotes.has(pane)) {
    const stored = getQuote(pane);
    quotes.set(pane, stored ? { text: stored, originId: null } : null);
  }
  return quotes.get(pane) ?? null;
}

export function setPaneQuote(pane: string, text: string, originId: string | null): void {
  const clipped = clipQuote(text);
  if (!pane || !clipped) return;
  quotes.set(pane, { text: clipped, originId });
  setQuote(pane, clipped);
  emit();
}

export function clearPaneQuote(pane: string): void {
  if (!pane) return;
  quotes.set(pane, null);
  setQuote(pane, '');
  emit();
}

/** 草稿被清空时存储里的引用会一起没掉；内存里还留着的引用重新写回去 */
export function persistPaneQuote(pane: string): void {
  const q = quoteOf(pane);
  if (q) setQuote(pane, q.text);
}

export function usePaneQuote(pane: string): PaneQuote | null {
  return useSyncExternalStore(subscribe, () => quoteOf(pane));
}

// ---------- 选字浮层 ----------

export function selectionPop(): SelectionPop | null {
  return popover;
}

export function showSelectionPop(next: SelectionPop | null): void {
  const same = popover === next || (popover && next && popover.text === next.text && popover.x === next.x && popover.y === next.y);
  if (same) return;
  popover = next;
  emit();
}

export function closeSelectionPop(): boolean {
  if (!popover) return false;
  popover = null;
  emit();
  return true;
}

export function useSelectionPop(): SelectionPop | null {
  return useSyncExternalStore(subscribe, selectionPop);
}

// ---------- 把光标交给发送框 ----------

export function registerComposeFocus(fn: (() => void) | null): void {
  focusCompose = fn;
}

export function focusComposeBox(): void {
  focusCompose?.();
}

export function storeVersionForTest(): number {
  return version;
}
