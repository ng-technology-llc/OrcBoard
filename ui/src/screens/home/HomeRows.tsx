/**
 * 首页卡下那组可点的行（#1650，样稿 A）
 *
 * 一组白底分组列表（surfaces.css 的 .group），每行整行可点、最小高 44：
 * 点了在这一行下面原位展开原来那一块的内容，再点收起；焦点一直留在这一行的按钮上，
 * `aria-expanded` 跟着变。行尾 ▸／▾ 照折叠入口的大小（rules.md「折叠入口」，#1546）。
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import React from 'react';
import { useWidth } from '../../ui/useWidth';

export interface HomeRowProps {
  /** 这一行的名字（data-home-row），展开状态按它记 */
  rowKey: string;
  /** 行上的字：记号加一句话，例如「▲ 无人处理 · 1 处异常」 */
  label: React.ReactNode;
  open: boolean;
  onToggle: (rowKey: string) => void;
  /** 展开后的内容 */
  children: React.ReactNode;
  /** 给既有用例认的旧属性（例如 data-home-confirmed-sec） */
  extra?: Record<string, string>;
}

export function HomeRow({ rowKey, label, open, onToggle, children, extra }: HomeRowProps): React.JSX.Element {
  const bodyId = `home-row-body-${rowKey}`;
  return (
    <li className="home-row" data-home-row={rowKey} {...extra}>
      <button
        type="button"
        className="group-row home-row__btn"
        aria-expanded={open}
        aria-controls={open ? bodyId : undefined}
        onClick={() => onToggle(rowKey)}
      >
        <span className="group-row__main home-row__label">{label}</span>
        <span className="home-row__arrow" aria-hidden="true">{open ? '▾' : '▸'}</span>
      </button>
      {open ? (
        <div className="home-row__body" id={bodyId}>
          {children}
        </div>
      ) : null}
    </li>
  );
}

export interface HomeRowsProps {
  children: React.ReactNode;
}

/** 行的容器：一组白底分组列表，行与行之间不画线；窄屏上方加组标题「全部项目」（#2348） */
export function HomeRows({ children }: HomeRowsProps): React.JSX.Element {
  const { isNarrow } = useWidth();
  return (
    <div className="home-rows-wrap">
      {isNarrow ? <h2 className="group-title home-group-title home-rows__title">全部项目</h2> : null}
      <ul className="group home-rows" data-home-rows="1" aria-label="其余进展">
        {children}
      </ul>
    </div>
  );
}
