/**
 * 和内容并排的面板（≥1280、调用方要并排时 ui/Sheet 的那种摆法，#1630）：页面上的一栏，非模态、不带遮罩、不圈焦点。
 *
 * 并排时用不着对话框库，这里不引 Radix：工作台 1440 进页面就开着「工人和需求」面板，
 * 面板要是带着 Radix Dialog（连带菜单那一块）就全进了首屏，首屏字节超预算（#1643）。
 * ui/Sheet 并排时也交给这里画，两处是同一份实现；样子、读屏名字（标题）、关闭键和 Sheet 一样。
 *
 * - 打开时焦点落在第一个控件上（文字输入框不抢），关后焦点回到打开它的按钮（focus.ts 的焦点归还表）。
 * - 不登记 Esc 层：焦点不在面板里时 Esc 照页面原来的走（工作台进页面就并排开着面板，Esc 照旧回首页）；
 *   焦点在面板里（不在文字输入框里）按 Esc 关面板，面板里还开着别的一层（原位确认、菜单等）时先由 Layers 关那一层。
 * - 点旁边的内容不关面板。
 *
 * 不变式：除 as const 外禁止一切类型断言。部件不引用画面。
 */

import { useEffect, useId, useLayoutEffect, useRef, type KeyboardEvent as ReactKeyboardEvent, type ReactNode } from 'react';
import { useLayers } from './Layers';
import { getFocusableElements, recordFocus, restoreFocus } from './focus';
import './sheet.css';

export interface SideSheetProps {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** 面板标题（20 加粗），同时是面板的读屏名字 */
  title: string;
  /** 关闭键的读屏标签 */
  closeLabel?: string;
  className?: string;
  children: ReactNode;
}

/** 文字输入框：打开面板时不抢焦点（同 Dialog.tsx，#1538） */
export function isTextEntry(el: HTMLElement): boolean {
  return el.matches('input, textarea');
}

export function CloseIcon() {
  return (
    <svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
      <path d="M6 6l12 12M18 6L6 18" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
    </svg>
  );
}

export function SideSheet({ open, onOpenChange, title, closeLabel = '关闭', className, children }: SideSheetProps) {
  const id = useId();
  const titleId = `${id}-title`;
  const { hasOpenLayers } = useLayers();
  const panelRef = useRef<HTMLDivElement | null>(null);

  // 在面板内容拿焦点之前记下打开它的按钮（Safari 点按钮不给焦点，focus.ts 会用刚点的那个）
  useLayoutEffect(() => {
    if (open) recordFocus(id);
  }, [open, id]);

  // 打开时焦点落在第一个控件上（通常是关闭键），文字输入框不抢；键盘用户能直接操作面板。
  // 每次打开只放一次：开发时 StrictMode 把挂载效果跑两遍，第二遍不能把调用方已经还回去的焦点再拿走
  const focusedOpen = useRef(false);
  useEffect(() => {
    if (!open) {
      focusedOpen.current = false;
      return;
    }
    if (focusedOpen.current) return;
    focusedOpen.current = true;
    const panel = panelRef.current;
    if (!panel) return;
    const first = getFocusableElements(panel).find((el) => !isTextEntry(el));
    (first ?? panel).focus();
  }, [open]);

  // 关后归还焦点
  useEffect(() => {
    if (!open) restoreFocus(id);
  }, [open, id]);

  if (!open) return null;

  const onKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    // 文字输入框里的 Esc 照 Layers 的规矩先让框失焦；经传送门挂在面板里的东西（菜单等）的按键也会冒到这里，只认面板自己 DOM 里的
    if (event.key !== 'Escape' || event.nativeEvent.isComposing) return;
    // 面板里还开着别的一层（原位确认、菜单等登记过的）：Esc 先由 Layers 关那一层
    if (hasOpenLayers()) return;
    const target = event.target;
    if (!(target instanceof HTMLElement) || !event.currentTarget.contains(target) || isTextEntry(target)) return;
    event.preventDefault();
    event.stopPropagation();
    onOpenChange(false);
  };

  return (
    <div
      ref={panelRef}
      role="dialog"
      id={id}
      aria-labelledby={titleId}
      tabIndex={-1}
      data-state="open"
      className={className ? `sheet ${className}` : 'sheet'}
      data-sheet-placement="side"
      onKeyDown={onKeyDown}
    >
      <div className="sheet__head">
        <h2 id={titleId} className="sheet__title">
          {title}
        </h2>
        <button type="button" className="sheet__close" aria-label={closeLabel} onClick={() => onOpenChange(false)}>
          <CloseIcon />
        </button>
      </div>
      <div className="sheet__body">{children}</div>
    </div>
  );
}

export default SideSheet;
