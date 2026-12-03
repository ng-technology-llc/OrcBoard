import React from 'react';
import { Text } from '../../parts/Text';
import { StatusWord } from '../../parts/words/StatusWord';
import { TimeText } from '../../parts/words/TimeText';
import './action.css';
import './action-row.css';

/**
 * 待办卡（种类 action）：同一个外观的卡，按钮「已处理」「查看对话 ›」。
 * 点「已处理」后由调用方写入 handledAt，卡原位收成「✓ 已处理 · 时刻 · 撤销」一行。
 * 设计依据：docs/design/inbox.md 第 11 行（下一步、第 i 项、查看对话）；断线时左线变灰、按钮停用、卡底写原因。
 */
export interface ActionCardProps {
  /** 事项标题（看板给的 shown_title） */
  title: string;
  /** 项目名；工作台里可以不传 */
  project?: string;
  /** 交代的时刻（ISO 时间），显示为等了多久 */
  since?: string | null;
  /** 现状一句（看板给的 shown_now） */
  now?: string;
  /** 下一步（有则写）；看板给的 next 原样写 */
  next?: string;
  /** 这一项在待办里的位置：第 index 项，共 total 项（从 1 起） */
  position?: { index: number; total: number };
  /** 已处理的时刻（ISO 时间）；有值时卡收成一行 */
  handledAt?: string | null;
  /** 断线：按钮停用，左线变灰，卡底写原因 */
  offline?: boolean;
  onHandled?: () => void;
  onUndo?: () => void;
  onView?: () => void;
}

export function ActionCard({
  title,
  project,
  since,
  now,
  next,
  position,
  handledAt,
  offline = false,
  onHandled,
  onUndo,
  onView,
}: ActionCardProps): React.JSX.Element {
  if (handledAt) {
    return (
      <article className="action-card action-card--handled" data-testid="action-card" data-handled="yes">
        <div className="action-card__handled-line">
          <Text className="action-card__handled-title">{title}</Text>
          <span className="action-card__handled-state">
            <StatusWord status="已处理" />
            <TimeText at={handledAt} prefix=" · " />
          </span>
          {onUndo ? (
            <button type="button" className="action-card__btn action-card__btn--link" onClick={onUndo}>
              撤销
            </button>
          ) : null}
        </div>
      </article>
    );
  }

  const cls = ['action-card', offline ? 'action-card--offline' : ''].filter(Boolean).join(' ');
  return (
    <article className={cls} data-testid="action-card" data-handled="no" data-offline={offline ? 'yes' : 'no'}>
      <header className="action-card__head">
        <StatusWord status="待办" offline={offline} />
        {project ? <Text className="action-card__project">{project}</Text> : null}
        {since ? <TimeText since={since} className="action-card__time" /> : null}
      </header>
      <Text as="h3" className="action-card__title">{title}</Text>
      {now ? <Text className="action-card__now">{now}</Text> : null}
      {next ? <Text className="action-card__next">{next}</Text> : null}
      <footer className="action-card__actions">
        {position ? (
          <span className="action-card__pos">{`第 ${position.index} 项待办，共 ${position.total} 项`}</span>
        ) : null}
        {onHandled ? (
          <button
            type="button"
            className="action-card__btn action-card__btn--primary"
            onClick={onHandled}
            disabled={offline}
          >
            已处理
          </button>
        ) : null}
        {onView ? (
          <button type="button" className="action-card__btn" onClick={onView} disabled={offline}>
            查看对话 ›
          </button>
        ) : null}
      </footer>
      {offline ? <p className="action-card__offline">无法连接看板服务，暂不能操作</p> : null}
    </article>
  );
}

export default ActionCard;
