/**
 * 分段控件：面板分段、清单筛选用（#1630）
 *
 * 规范：docs/design/rules.md「部件」表「分段控件」——44 高胶囊底（比所在底深一档），
 * 选中段白底加 --shadow-seg，15 字；role="tablist"。
 * - 每段是 role="tab" 的按钮，带 aria-selected；只有选中段在 Tab 顺序里（tabIndex 0），其余 -1。
 * - 左右方向键切到上一段、下一段（到头绕回），Home、End 切到第一段、最后一段；焦点跟着选中段走。
 * - 调用方给 panelId 时，选中段带 aria-controls 指向它。
 *
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。部件不引用画面。
 */

import { useId, useRef, type KeyboardEvent, type ReactNode } from 'react';
import './sheet.css';

export interface SegmentedOption<T extends string> {
  value: T;
  /** 段名：固定文字；要放后台给的字符串时调用方先包 parts/Text */
  label: ReactNode;
}

export interface SegmentedProps<T extends string> {
  options: readonly SegmentedOption<T>[];
  value: T;
  onChange: (value: T) => void;
  /** 整组的读屏名字 */
  ariaLabel: string;
  /** 所在的底：页面底（默认，胶囊底 --fill-3）或白卡（--fill） */
  on?: 'canvas' | 'surface';
  /** 调用方的 tabpanel 的 id：给了就让选中段 aria-controls 指向它 */
  panelId?: string;
  className?: string;
}

/** 按键后要切到第几段；不是方向键返回 null（纯函数，单测直接测） */
export function nextSegmentIndex(key: string, current: number, count: number): number | null {
  if (count <= 0) return null;
  switch (key) {
    case 'ArrowRight':
      return (current + 1) % count;
    case 'ArrowLeft':
      return (current - 1 + count) % count;
    case 'Home':
      return 0;
    case 'End':
      return count - 1;
    default:
      return null;
  }
}

export function Segmented<T extends string>({
  options,
  value,
  onChange,
  ariaLabel,
  on = 'canvas',
  panelId,
  className,
}: SegmentedProps<T>) {
  const groupId = useId();
  const tabsRef = useRef<(HTMLButtonElement | null)[]>([]);
  const selectedIndex = Math.max(
    0,
    options.findIndex((o) => o.value === value),
  );

  function onKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    const next = nextSegmentIndex(event.key, selectedIndex, options.length);
    if (next === null) return;
    event.preventDefault();
    const option = options[next];
    if (!option) return;
    tabsRef.current[next]?.focus();
    if (option.value !== value) onChange(option.value);
  }

  return (
    <div
      role="tablist"
      aria-label={ariaLabel}
      aria-orientation="horizontal"
      className={className ? `segmented ${className}` : 'segmented'}
      data-on={on}
      onKeyDown={onKeyDown}
    >
      {options.map((option, index) => {
        const selected = index === selectedIndex;
        const { label } = option;
        return (
          <button
            key={option.value}
            ref={(el) => {
              tabsRef.current[index] = el;
            }}
            type="button"
            role="tab"
            id={`${groupId}-tab-${index}`}
            className="segmented__tab"
            aria-selected={selected ? 'true' : 'false'}
            aria-controls={selected && panelId ? panelId : undefined}
            tabIndex={selected ? 0 : -1}
            onClick={() => {
              if (option.value !== value) onChange(option.value);
            }}
          >
            {label}
          </button>
        );
      })}
    </div>
  );
}

export default Segmented;
