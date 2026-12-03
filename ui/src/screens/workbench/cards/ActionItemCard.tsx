import React from 'react';
import type { WorkbenchActionItem } from './types';
import { StatusWord } from '../../../parts/words/StatusWord';
import { TimeText } from '../../../parts/words/TimeText';
import { Text } from '../../../parts/Text';
// 白卡样式（底色、阴影、圆角、内边距）跟着卡走：直接打开聊天页时，待你决定页和首页都没加载过它（#2082）
import '../../../cards/action/action.css';

export interface ActionItemCardProps {
  item: WorkbenchActionItem;
  offline?: boolean;
  handled?: boolean;
  handledAt?: string | null;
  onHandled?: (key: string, sig: string) => void;
  onUndo?: (key: string) => void;
}

export function ActionItemCard({
  item,
  offline = false,
  handled = false,
  handledAt,
  onHandled,
  onUndo,
}: ActionItemCardProps): React.JSX.Element {
  if (handled) {
    return (
      <article
        className="action-card lp-req action-card--handled"
        data-testid="action-card"
        data-lp-act={item.id}
        data-handled="yes"
      >
        <div className="action-card__handled-line">
          <Text className="action-card__handled-title">{item.title}</Text>
          <span className="action-card__handled-state">
            <StatusWord status="已处理" />
            <TimeText at={handledAt} prefix=" · " />
          </span>
          {onUndo ? (
            <button
              type="button"
              className="action-card__btn action-card__btn--link"
              onClick={() => onUndo(item.key)}
            >
              撤销
            </button>
          ) : null}
        </div>
      </article>
    );
  }

  const cls = ['action-card', 'lp-req', offline ? 'action-card--offline' : '']
    .filter(Boolean)
    .join(' ');

  return (
    <article
      className={cls}
      data-testid="action-card"
      data-lp-act={item.id}
      data-handled="no"
      data-offline={offline ? 'yes' : 'no'}
    >
      <header className="action-card__head">
        <StatusWord status="待办" offline={offline} />
        {item.since ? <TimeText since={item.since} className="action-card__time" /> : null}
      </header>
      <Text as="h3" className="lp-req-1 action-card__title">{item.title}</Text>
      {item.now ? <Text as="p" className="lp-req-2 action-card__now">{item.now}</Text> : null}
      {item.next ? <Text as="p" className="lp-req-3 action-card__next">{item.next}</Text> : null}
      {item.waitingQuestion ? (
        <Text as="p" className="lp-req-3 action-card__q" data-lp-act-q={item.waitingQuestion}>
          {item.waitingQuestion}
        </Text>
      ) : null}
      <footer className="action-card__actions">
        {onHandled ? (
          <button
            type="button"
            className="action-card__btn action-card__btn--primary"
            onClick={() => onHandled(item.key, item.sig)}
            disabled={offline}
          >
            已处理
          </button>
        ) : null}
      </footer>
      {offline ? (
        <p className="action-card__offline" role="note">
          无法连接看板服务，暂不能操作
        </p>
      ) : null}
    </article>
  );
}

export default ActionItemCard;
