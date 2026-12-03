/**
 * 选字引用：划选领队消息里的几个字，选区旁边弹出「引用」，点它把选中的字引到发送框（换掉先前的引用）。
 * 浮层挂在页面最外层，Esc 先关它；被 Esc 关掉的浮层在选区变了之前不再弹回来（松开 Esc 的 keyup、滚动、清引用都不算变）。
 * 「选区变没变」看选区本身（起止节点、偏移和文字），不看它在屏幕上的位置。选区不在领队消息里就不出现。
 *
 * Esc 的先后：先关最上面已打开的层（对话框、盖在内容上的面板、折叠组，以及选字浮层，都在层级栈里）；
 * 都没有时清输入框上方的引用（含刷新后恢复出来的），焦点还给原消息的「回复」；再没有才走工作台原有的 Esc。
 * 引用不进层级栈：按键当时焦点在对话栏或页面上、且层级栈是空的才由这里清引用；
 * 焦点在发送框里归发送框自己，在面板、对话框里归它们。
 */

import { useCallback, useEffect, useRef } from 'react';
import { createPortal } from 'react-dom';
import { isInputElement, useLayers, useRegisterLayer } from '../../../../ui/Layers';
import {
  clearPaneQuote,
  closeSelectionPop,
  focusComposeBox,
  quoteOf,
  selectionPop,
  setPaneQuote,
  showSelectionPop,
  useSelectionPop,
} from './store';
import { clipQuote } from './format';

function leadRowOf(node: Node | null): HTMLElement | null {
  const el = node instanceof HTMLElement ? node : (node?.parentElement ?? null);
  const row = el?.closest<HTMLElement>('.message-row[data-sender="lead"]') ?? null; // copy-ok: DOM 选择器
  return row && row.closest('[data-testid="wb-conversation"]') ? row : null;
}

/** 一个选区本身：起止节点、偏移和选中的字（不含屏幕位置） */
interface PickKey {
  text: string;
  startNode: Node;
  startOffset: number;
  endNode: Node;
  endOffset: number;
}

/** 当前选区在一条领队消息里时，给出选中的字、浮层位置和选区本身；否则 null */
function readSelection(): { text: string; x: number; y: number; key: PickKey } | null {
  const sel = typeof window === 'undefined' ? null : window.getSelection();
  if (!sel || sel.rangeCount === 0 || sel.isCollapsed) return null;
  const range = sel.getRangeAt(0);
  const row = leadRowOf(range.commonAncestorContainer);
  if (!row) return null;
  const text = clipQuote(sel.toString());
  if (!text) return null;
  const rect = range.getBoundingClientRect();
  const key = {
    text,
    startNode: range.startContainer,
    startOffset: range.startOffset,
    endNode: range.endContainer,
    endOffset: range.endOffset,
  };
  return { text, x: rect.right, y: rect.bottom, key };
}

function sameKey(a: PickKey | null, b: PickKey | null): boolean {
  return (
    !!a &&
    !!b &&
    a.text === b.text &&
    a.startNode === b.startNode &&
    a.startOffset === b.startOffset &&
    a.endNode === b.endNode &&
    a.endOffset === b.endOffset
  );
}

/**
 * 焦点在对话栏里（工作台 data-slot 含 conversation 的那一栏：聊天记录、提醒条、题卡、「待送达」、发送框），
 * 或落在页面上（body）：这时 Esc 才可能轮到清引用。面板、对话框、页头不算
 */
function focusOnConversationOrPage(): boolean {
  const el = document.activeElement;
  if (!el || el === document.body || el === document.documentElement) return true;
  return el.closest('[data-slot*="conversation"]') !== null && el.closest('[role="dialog"]') === null;
}

/** 清掉这个窗格的引用，焦点还给引它的那条消息的「回复」；没有引用时返回 false */
function clearQuote(pane: string): boolean {
  const q = quoteOf(pane);
  if (!q) return false;
  clearPaneQuote(pane);
  const origin = q.originId
    ? document.querySelector<HTMLElement>(`[data-message-id="${CSS.escape(q.originId)}"] .message-action-btn`)
    : null;
  origin?.focus();
  return true;
}

export function SelectionPop({ pane }: { pane: string }) {
  const pop = useSelectionPop();
  const { hasOpenLayers } = useLayers();
  /** 被 Esc 关掉时的那个选区：选区没变就不再弹出 */
  const dismissed = useRef<PickKey | null>(null);

  useEffect(() => {
    let dragging = false;
    const refresh = () => {
      const read = readSelection();
      if (read && sameKey(read.key, dismissed.current)) return;
      dismissed.current = null;
      showSelectionPop(read ? { text: read.text, x: read.x, y: read.y } : null);
    };
    const onDown = () => {
      dragging = true;
      dismissed.current = null;
    };
    const onUp = () => {
      dragging = false;
      refresh();
    };
    const onChange = () => {
      if (!dragging) refresh();
    };
    // 浮层开着时按下 Esc，不管最后是哪里把它关掉（层级栈、发送框），都记下当时的选区
    const onEscDown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || e.isComposing || !selectionPop()) return;
      dismissed.current = readSelection()?.key ?? null;
    };
    document.addEventListener('mousedown', onDown);
    document.addEventListener('mouseup', onUp);
    document.addEventListener('keyup', onUp);
    document.addEventListener('touchend', onUp);
    document.addEventListener('selectionchange', onChange);
    window.addEventListener('keydown', onEscDown, true);
    return () => {
      document.removeEventListener('mousedown', onDown);
      document.removeEventListener('mouseup', onUp);
      document.removeEventListener('keyup', onUp);
      document.removeEventListener('touchend', onUp);
      document.removeEventListener('selectionchange', onChange);
      window.removeEventListener('keydown', onEscDown, true);
      closeSelectionPop();
    };
  }, []);

  // 清引用的 Esc：挂在 document 的冒泡阶段，排在发送框、面板自己的按键处理（React 根节点）之后，
  // 在层级栈的 Esc（window 冒泡阶段：关层或退回首页）之前；别人已经处理过的（defaultPrevented）不碰
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== 'Escape' || e.isComposing || e.keyCode === 229 || e.defaultPrevented) return;
      if (isInputElement(document.activeElement) || hasOpenLayers() || !focusOnConversationOrPage()) return;
      if (!clearQuote(pane)) return;
      e.preventDefault();
      e.stopPropagation();
    };
    document.addEventListener('keydown', onKey);
    return () => document.removeEventListener('keydown', onKey);
  }, [pane, hasOpenLayers]);

  const closePop = useCallback(() => {
    dismissed.current = readSelection()?.key ?? dismissed.current;
    closeSelectionPop();
  }, []);
  useRegisterLayer({ id: 'wb-selection-quote', isOpen: pop !== null, close: closePop });

  if (!pop || typeof document === 'undefined') return null;
  const width = typeof window === 'undefined' ? 1024 : window.innerWidth;
  const left = Math.max(8, Math.min(pop.x, width - 72));
  return createPortal(
    <button
      type="button"
      className="wbq-pop"
      style={{ left, top: pop.y + 8 }}
      onMouseDown={(e) => e.preventDefault()}
      onClick={() => {
        setPaneQuote(pane, pop.text, null);
        window.getSelection()?.removeAllRanges();
        closeSelectionPop();
        focusComposeBox();
      }}
    >
      引用
    </button>,
    document.body,
  );
}
