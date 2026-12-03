import type { ReactElement } from 'react';
import type { MessageProps } from './types';
import { Markdown } from './Markdown';
import { Text } from '../Text';

export function Message({
  id,
  sender = 'agent',
  text,
  time,
  status,
  statusText,
  title,
  isLastUserMessage = false,
  actions,
  isNewDivider = false,
  onAction,
  className,
  children,
}: MessageProps): ReactElement {
  if (isNewDivider) {
    return (
      <div
        className="new-messages-divider"
        role="separator"
        data-message-id={id}
        data-testid="new-messages-divider"
      >
        <span className="new-messages-mark">◆</span>
        <span className="new-messages-text">
          <Text>以下为新消息</Text>
        </span>
      </div>
    );
  }

  const isUser = sender === 'user';
  const rowClasses = [
    'message-row',
    `sender-${sender}`,
    className,
  ]
    .filter(Boolean)
    .join(' ');

  let statusGlyph = '';
  let defaultStatusText = '';
  let statusClass = '';

  if (status === 'sending') {
    statusGlyph = '✻';
    defaultStatusText = '发送中';
    statusClass = 'status-sending';
  } else if (status === 'pending') {
    statusGlyph = '○';
    defaultStatusText = '待送达';
    statusClass = 'status-pending';
  } else if (status === 'delivered') {
    statusGlyph = '✓';
    defaultStatusText = '已送达';
    // 只有最后一条自己的话带颜色，更早的「已送达」是灰色、不加粗
    statusClass = isUser
      ? isLastUserMessage
        ? 'status-delivered'
        : 'status-delivered-past'
      : 'status-delivered';
  } else if (status === 'failed') {
    statusGlyph = '▲';
    defaultStatusText = '未送达';
    statusClass = 'status-failed';
  }

  const finalStatusText = statusText || defaultStatusText;
  const hasFooter = Boolean(time || status || (actions && actions.length > 0));

  // 正文在气泡里；时间、状态词、动作是气泡下面单独一行，不在气泡的底色里（样稿 A，#1640）
  return (
    <div className={rowClasses} data-message-id={id} data-sender={sender}>
      <div className="message-bubble">
        {title && <Text as="div" className="message-title">{title}</Text>}
        {children ? children : text ? <Markdown text={text} /> : null}
      </div>
      {hasFooter && (
        <div className="message-footer">
          {time && (
            <span className="message-time">
              <Text>{time}</Text>
            </span>
          )}
          {status && (
            <span
              className={`message-status ${statusClass}`.trim()}
              data-status={status}
            >
              <span
                className={status === 'sending' ? 'glyph-spinning' : 'status-glyph'}
              >
                {statusGlyph}
              </span>
              <span className="status-word">
                <Text>{finalStatusText}</Text>
              </span>
            </span>
          )}
          {actions && actions.length > 0 && (
            <div className="message-actions">
              {actions.map((act, idx) => (
                <button
                  key={act.action || act.label || idx}
                  type="button"
                  className="message-action-btn"
                  disabled={act.disabled}
                  onClick={() => {
                    if (act.onClick) act.onClick();
                    if (onAction) onAction(act);
                  }}
                >
                  <Text>{act.label}</Text>
                </button>
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export default Message;
