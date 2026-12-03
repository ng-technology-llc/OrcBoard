/**
 * 面板部件：窄屏从底部升起，宽屏是右侧浮起的白卡（#1630）
 *
 * 规范：docs/design/rules.md「部件」表「底部面板 / 右侧浮卡」，取值见同文「圆角和阴影」「间距」。
 * - 窄于 1024：从底部升起，顶到页头下方，上两角 28 圆角，顶部拖动条，标题加关闭键；向下拖过面板高度的 1/3 就关。
 * - ≥1024：右侧 360–400 宽白卡，24 圆角，离视口边 16。
 *   1024–1279 一律盖在内容上（带遮罩、模态）；≥1280 时调用方给 `side` 就和内容并排（非模态、不带遮罩），
 *   这时 Sheet 就地渲染，调用方把它放在内容旁边的横排（flex）容器里，内容自己让出宽度。
 *   并排那种摆法由 SideSheet.tsx 画（不引 Radix）；调用方只会并排时可以直接用 SideSheet，不把对话框库带进首屏（#1643）。
 * - 关闭：Esc（经 Layers，一次只关最上面一层）、关闭键、点遮罩；关后焦点回到打开它的按钮。
 *   模态时 Tab 不跑出面板（Radix 的焦点圈）；并排时旁边的内容照常可用，不圈焦点。
 *
 * 盖在内容上时和 Dialog.tsx 同一套做法：Radix Dialog 加 Layers 加 focus.ts 的焦点归还表。
 *
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。部件不引用画面。
 */

import {
  useCallback,
  useEffect,
  useId,
  useLayoutEffect,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from 'react';
import * as RadixDialog from '@radix-ui/react-dialog';
import { useLayers } from './Layers';
import { useWidth } from './useWidth';
import { getFocusableElements, getFocusRecord, isHtmlElement, recordFocus, restoreFocus } from './focus';
import { sheetPlacement, type SheetPlacement } from './sheet-placement';
import { CloseIcon, SideSheet, isTextEntry } from './SideSheet';
import './sheet.css';
import './sheet-bottom.css';

export { sheetPlacement, type SheetPlacement };

/** 向下拖过面板高度的这个比例就关 */
export const DRAG_CLOSE_RATIO = 1 / 3;

export interface SheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** 面板标题（20 加粗），同时是面板的读屏名字 */
  title: string;
  /** ≥1280 时和内容并排；不给就一律盖在内容上 */
  side?: boolean;
  /** 关闭键的读屏标签 */
  closeLabel?: string;
  className?: string;
  children: ReactNode;
}

/**
 * 向下拖动关闭：只在底部升起时用。拖动区是拖动条和标题行（关闭键除外）。
 * 移动和松手挂在 window 上，手指拖出拖动区也跟着走；不用 pointer capture，合成事件也能驱动。
 */
function useDragToClose(enabled: boolean, onClose: () => void) {
  const panelRef = useRef<HTMLDivElement | null>(null);
  const [offset, setOffset] = useState(0);
  const dragRef = useRef<{ startY: number; height: number; dy: number } | null>(null);
  const cleanupRef = useRef<(() => void) | null>(null);

  useEffect(() => () => cleanupRef.current?.(), []);

  useEffect(() => {
    if (!enabled) {
      cleanupRef.current?.();
      setOffset(0);
    }
  }, [enabled]);

  const onPointerDown = useCallback(
    (event: ReactPointerEvent<HTMLElement>) => {
      if (!enabled || !event.isPrimary || event.button > 0) return;
      const target = event.target;
      if (target instanceof Element && target.closest('button')) return;
      const panel = panelRef.current;
      if (!panel) return;
      dragRef.current = { startY: event.clientY, height: panel.getBoundingClientRect().height, dy: 0 };

      const move = (e: PointerEvent) => {
        const drag = dragRef.current;
        if (!drag) return;
        drag.dy = Math.max(0, e.clientY - drag.startY);
        setOffset(drag.dy);
      };
      const up = () => {
        const drag = dragRef.current;
        stop();
        setOffset(0);
        if (drag && drag.height > 0 && drag.dy > drag.height * DRAG_CLOSE_RATIO) onClose();
      };
      const stop = () => {
        dragRef.current = null;
        window.removeEventListener('pointermove', move);
        window.removeEventListener('pointerup', up);
        window.removeEventListener('pointercancel', up);
        cleanupRef.current = null;
      };
      cleanupRef.current?.();
      cleanupRef.current = stop;
      window.addEventListener('pointermove', move);
      window.addEventListener('pointerup', up);
      window.addEventListener('pointercancel', up);
    },
    [enabled, onClose],
  );

  return { panelRef, offset, onPointerDown };
}

/**
 * 面板：标题和关闭键由面板自己画，调用方只往里放内容
 */
export function Sheet({ side = false, ...props }: SheetProps) {
  const width = useWidth();
  const placement = sheetPlacement(width.width, side);
  if (placement === 'side') return <SideSheet {...props} />;
  return <ModalSheet {...props} placement={placement} />;
}

/** 盖在内容上的两种摆法（底部升起、右侧浮卡）：模态，带遮罩 */
function ModalSheet({
  open,
  onOpenChange,
  title,
  closeLabel = '关闭',
  className,
  children,
  placement,
}: Omit<SheetProps, 'side'> & { placement: Exclude<SheetPlacement, 'side'> }) {
  const id = useId();
  const { registerLayer } = useLayers();
  const onOpenChangeRef = useRef(onOpenChange);

  useLayoutEffect(() => {
    onOpenChangeRef.current = onOpenChange;
  });

  // 在面板内容拿焦点之前记下打开它的按钮（Safari 点按钮不给焦点，focus.ts 会用刚点的那个）
  useLayoutEffect(() => {
    if (open) recordFocus(id);
  }, [open, id]);

  // 关后归还焦点：Radix 自己的归还已在 onCloseAutoFocus 里挡掉
  useEffect(() => {
    if (!open) restoreFocus(id);
  }, [open, id]);

  // close 必须稳定，否则 Layers 的栈顺序会在重渲染时被打乱
  const close = useCallback(() => {
    onOpenChangeRef.current(false);
  }, []);

  // 登记成一层，Esc 按层先关它（并排时不登记，见 SideSheet）
  useEffect(() => {
    if (!open) return;
    return registerLayer({ id, close, returnFocusTo: getFocusRecord(id) });
  }, [open, id, registerLayer, close]);

  const drag = useDragToClose(open && placement === 'bottom', close);
  // 记下最后挂上的遮罩，卸载时不清空：Radix 的「点外面」推迟到 click 才发，
  // 这时遮罩可能已随关闭卸掉（宿主同步回首页），仍要认得出是点在遮罩上
  const scrimRef = useRef<HTMLDivElement | null>(null);
  const keepScrim = useCallback((node: HTMLDivElement | null) => {
    if (node) scrimRef.current = node;
  }, []);

  const content = (
    <RadixDialog.Content
      ref={drag.panelRef}
      aria-modal="true"
      aria-describedby={undefined}
      className={className ? `sheet ${className}` : 'sheet'}
      data-sheet-placement={placement}
      style={drag.offset > 0 ? { transform: `translateY(${drag.offset}px)`, transition: 'none' } : undefined}
      onPointerDownOutside={(event) => {
        // 点遮罩只由遮罩自己的 onClick 关，Radix 的「点外面」不再关第二次（#1882）
        const target = event.detail.originalEvent.target;
        const scrim = scrimRef.current;
        if (scrim && target instanceof Node && scrim.contains(target)) event.preventDefault();
      }}
      onEscapeKeyDown={(event) => {
        // Esc 只由 Layers 处理，避免一次按键关两层
        event.preventDefault();
      }}
      onOpenAutoFocus={(event) => {
        // 焦点落在第一个控件上（通常是关闭键），文字输入框不抢
        event.preventDefault();
        const container = event.target;
        if (!isHtmlElement(container)) return;
        const first = getFocusableElements(container).find((el) => !isTextEntry(el));
        (first ?? container).focus();
      }}
      onCloseAutoFocus={(event) => {
        event.preventDefault();
      }}
    >
      {placement === 'bottom' && (
        <div className="sheet__grab" data-sheet-drag="" onPointerDown={drag.onPointerDown}>
          <span className="sheet__handle" aria-hidden="true" />
        </div>
      )}
      <div
        className="sheet__head"
        data-sheet-drag={placement === 'bottom' ? '' : undefined}
        onPointerDown={placement === 'bottom' ? drag.onPointerDown : undefined}
      >
        <RadixDialog.Title className="sheet__title">{title}</RadixDialog.Title>
        <RadixDialog.Close className="sheet__close" aria-label={closeLabel}>
          <CloseIcon />
        </RadixDialog.Close>
      </div>
      <div className="sheet__body">{children}</div>
    </RadixDialog.Content>
  );

  return (
    <RadixDialog.Root open={open} onOpenChange={(next) => onOpenChangeRef.current(next)}>
      <RadixDialog.Portal>
        {/* 点遮罩直接关，且只关这一次：Radix 的「点外面」监听在打开后下一拍才挂上，刚打开就点会落空，
            所以遮罩由自己的 onClick 关，「点外面」落在遮罩上时在 onPointerDownOutside 里挡掉（#1882） */}
        <RadixDialog.Overlay
          ref={keepScrim}
          className="sheet-scrim"
          data-sheet-placement={placement}
          onClick={close}
        />
        {content}
      </RadixDialog.Portal>
    </RadixDialog.Root>
  );
}

export default Sheet;
