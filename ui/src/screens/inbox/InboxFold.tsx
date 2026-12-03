/**
 * 待你决定的折叠入口（#1652，样稿 A）
 *
 * 整行可点、至少 44 高，正文字，行尾 ▸／▾，点开原位展开；不画上边线。
 * 清单末尾的「◆ 待查看 N ▸」「– 搁置 N 项 ▸」和卡里的「领队简报 ▸」「领队最近一条 ▸」都用它。
 * 展开与否按画面和入口记在浏览器里（同清单的其他折叠，useFold），刷新后照旧。
 * 不变式：除 as const 外没有类型断言。
 */

import React from 'react';
import type { ReactNode } from 'react';
import { useFold } from '../../parts/list/useFold';

export interface InboxFoldProps {
  /** 入口的编号：写在 data-inbox-fold 上，也是展开记忆的键 */
  id: string;
  /** 行首的状态记号（◆、–）；没有就不写 */
  mark?: string;
  title: string;
  /** 行尾的数（「3」「3 项」），写在段名后面 */
  count?: string;
  /** 数的类名（待查看的数是蓝色，见 inbox.css） */
  countClassName?: string;
  /** 外层的类名和属性（例如 data-inbox-glance） */
  className?: string;
  wrapProps?: Record<string, string>;
  children: ReactNode;
}

export function InboxFold({ id, mark, title, count, countClassName = '', className = '', wrapProps, children }: InboxFoldProps): React.JSX.Element {
  const fold = useFold('inbox', `fold-${id}`);
  const bodyId = `ib-fold-body-${id}`;
  return (
    <div className={`ib-fold ${fold.isOpen ? 'ib-fold--open' : ''} ${className}`.trim()} data-inbox-fold={id} {...wrapProps}>
      <button
        type="button"
        className="ib-fold-row"
        aria-expanded={fold.isOpen}
        aria-controls={bodyId}
        onClick={fold.toggle}
      >
        {mark ? <span className="ib-fold-mark" aria-hidden="true">{mark}</span> : null}
        <span className="ib-fold-title heading">{title}</span>
        {count ? <span className={`ib-fold-count ${countClassName}`.trim()}>{count}</span> : null}
        <span className="ib-fold-arrow" aria-hidden="true">{fold.isOpen ? '▾' : '▸'}</span>
      </button>
      {fold.isOpen ? (
        <div id={bodyId} className="ib-fold-body">
          {children}
        </div>
      ) : null}
    </div>
  );
}

export default InboxFold;
