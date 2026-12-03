import React, { useEffect, useRef } from 'react';
import type { WaitingCard } from './types';
import { Text } from '../../../parts/Text';

export interface ReminderBarProps {
  pane: string;
  card: WaitingCard;
  currentIndex: number;
  total: number;
  expanded: boolean;
  onToggle: () => void;
  onStep: (delta: number) => void;
  children: React.ReactNode;
}

export function ReminderBar({
  pane,
  card,
  currentIndex,
  total,
  expanded,
  onToggle,
  onStep,
  children,
}: ReminderBarProps): React.JSX.Element {
  const toggleLabel = `${card.prefix} ${card.title}`;
  // 「待你回答 N」「待办 N」前面带红色 ●（状态五档的记号，docs/design/status-legend.md）；「已回答」不带
  const marked = /^(待你回答|待办)/.test(card.prefix);
  const expandedRef = useRef<HTMLDivElement>(null);
  const wasExpandedRef = useRef<boolean>(expanded);

  // 从收起点开、变成展开的那一下，展开的卡取得焦点（#1508）。页面加载时已经展开的（手机对话区）不抢焦点，
  // 免得一打开就把焦点落进卡里。桌面的工作台与手机的对话区共用这个提醒条，焦点在这里管。
  useEffect(() => {
    const was = wasExpandedRef.current;
    wasExpandedRef.current = expanded;
    if (!expanded || was) return;
    const target = expandedRef.current?.querySelector<HTMLElement>('button:not([disabled]), textarea, input, [tabindex="0"]');
    target?.focus({ preventScroll: true });
  }, [expanded]);

  return (
    <section className="lp-reminder" data-lp-reminder={pane}>
      <div ref={expandedRef} className="lp-reminder-expanded" hidden={!expanded}>
        <div className={expanded ? 'lp-reminder-card' : ''} tabIndex={-1}>
          {expanded ? children : null}
        </div>
      </div>
      <div className="lp-reminder-bar lp-reminder-card" tabIndex={-1}>
        <button
          type="button"
          className="more-row lp-remind-toggle"
          onClick={onToggle}
          aria-label={toggleLabel}
          aria-expanded={expanded}
        >
          <span className="lp-remind-lead">
            {marked ? (
              <>
                <span className="lp-remind-mark" aria-hidden="true">
                  ●
                </span>{' '}
              </>
            ) : null}
            {card.prefix}
          </span>{' '}
          <Text className="lp-remind-title">{card.title}</Text>
        </button>
        {total > 1 ? (
          <span className="lp-remind-switch" data-remind-switch>
            <button
              type="button"
              className="btn lp-remind-step"
              data-remind-step="-1"
              aria-label="上一题"
              disabled={currentIndex === 0}
              onClick={() => onStep(-1)}
            >
              ‹
            </button>
            <span className="lp-remind-num">
              {currentIndex + 1}/{total}
            </span>
            <button
              type="button"
              className="btn lp-remind-step"
              data-remind-step="1"
              aria-label="下一题"
              disabled={currentIndex === total - 1}
              onClick={() => onStep(1)}
            >
              ›
            </button>
          </span>
        ) : null}
      </div>
    </section>
  );
}

export default ReminderBar;
