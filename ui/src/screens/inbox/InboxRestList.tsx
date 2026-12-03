/**
 * 待你决定的清单（#1490，样稿 A 改成白底分组列表 #1651）
 *
 * 每一行：标题，第二行「● 项目 · 已等待多久」。状态只写记号（● 红、▲ 琥珀），状态词放在记号的 aria-label 里；
 * 「待你回答」几个字只在卡上和段标题里写。
 * - 手机（一栏）：列选中项以外的「其余 N 个问题」，N 就是这里的行数；行尾「›」。
 * - 宽屏（两栏）：左列列出全部事项，不写段标题；选中的那一行 `--fill-2` 底、`aria-current`。
 * - 在这台浏览器点过「已处理」的待办照旧列着，第二行写「✓ 已处理 · 时刻」，行尾「撤销」（#2089，和待办卡收起的说法一致）；
 *   段标题的 N 不数它们，和页头、详情底部同一个数。
 * 鼠标悬停、键盘聚焦的样式在 inbox.css。
 */

import React from 'react';
import { Text } from '../../parts/Text';
import { StatusWord } from '../../parts/words/StatusWord';
import { TimeText } from '../../parts/words/TimeText';
import type { InboxItem } from './inboxModel';

const MARK: Record<InboxItem['status']['tone'], string> = { red: '●', amber: '▲' };

export interface InboxRestListProps {
  items: readonly InboxItem[];
  onPick: (key: string) => void;
  /** 段标题（手机的「其余 N 个问题」）；不传就不写 */
  heading?: string | null;
  /** 清单区域名；未传 heading 时使用 */
  listLabel?: string;
  /** 选中的那一项（宽屏清单里也列着它） */
  currentKey?: string | null;
  /** 已处理那一行的「撤销」 */
  onUndo?: (key: string) => void;
}

/** 这一行点过「已处理」时的时刻，否则 null */
function handledAtOf(item: InboxItem): string | null {
  return item.kind === 'action' && item.handledAt ? item.handledAt : null;
}

/**
 * 「其余 N 个问题」：剩下的全是题才说「问题」，夹着待办写「其余 N 项」（copy.md，和首页同一写法 #1649）。
 * N 不数已处理的待办（#2089）；剩下的全是已处理的，就不写段标题。
 */
export function restHeading(items: readonly InboxItem[]): string | null {
  const open = items.filter((it) => !handledAtOf(it));
  if (open.length === 0) return null;
  return open.every((it) => it.kind === 'question')
    ? `其余 ${open.length} 个问题`
    : `其余 ${open.length} 项`;
}

export function InboxRestList({ items, onPick, heading, listLabel, currentKey, onUndo }: InboxRestListProps): React.JSX.Element | null {
  if (items.length === 0) return null;
  return (
    <section className="ib-rest" aria-label={listLabel ?? heading ?? '待你决定的事项'}>
      {heading ? <h2 className="ib-rest-h group-title">{heading}</h2> : null}
      <ul className="ib-rest-list group">
        {items.map((item) => {
          const current = item.key === currentKey;
          const handledAt = handledAtOf(item);
          return (
            <li key={item.key} className={handledAt ? 'ib-rest-item ib-rest-item--handled' : 'ib-rest-item'}>
              <button
                type="button"
                className="ib-rest-row group-row"
                data-inbox-pick={item.key}
                data-inbox-lead={item.projectId}
                aria-current={current ? 'true' : undefined}
                onClick={() => onPick(item.key)}
                onKeyDown={(e) => {
                  // 回车当场换到这一项（不等按钮的 click），并挡掉随后那次 click，免得换两次
                  if (e.key === 'Enter') {
                    e.preventDefault();
                    onPick(item.key);
                  }
                }}
              >
                <span className="ib-rest-body group-row__main">
                  <Text as="span" className="ib-what">{item.what}</Text>
                  {handledAt ? (
                    <span className="ib-rest-meta">
                      <StatusWord status="已处理" />
                      <TimeText at={handledAt} prefix=" · " />
                    </span>
                  ) : (
                    <span className="ib-rest-meta">
                      <span
                        className={`ib-st ib-st--${item.status.tone}`}
                        role="img"
                        aria-label={item.status.word}
                      >
                        {MARK[item.status.tone]}
                      </span>
                      {' '}
                      <span className="ib-project-label"><Text>{item.projectName}</Text></span>
                      {item.waited ? <span> · 已等待 <Text>{item.waited}</Text></span> : null}
                    </span>
                  )}
                </span>
                {handledAt ? null : <span className="ib-rest-go group-row__end" aria-hidden="true">›</span>}
              </button>
              {handledAt && onUndo ? (
                <button type="button" className="ib-rest-undo" onClick={() => onUndo(item.key)}>
                  撤销
                </button>
              ) : null}
            </li>
          );
        })}
      </ul>
    </section>
  );
}
