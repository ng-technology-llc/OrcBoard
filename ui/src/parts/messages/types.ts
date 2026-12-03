import type { ReactNode } from 'react';

export type MessageSender = 'user' | 'agent' | 'lead' | 'system'; // copy-ok: 消息来源标识符

export type MessageStatus = 'sending' | 'pending' | 'delivered' | 'failed';

export interface MessageAction {
  label: string;
  action?: string;
  onClick?: () => void;
  disabled?: boolean;
}

export interface MessageItem {
  id: string;
  /**
   * 不是一条消息、直接画给它的节点（工作台把答题卡按题的时刻插进对话里用它，`#1197`）。
   * 给了它就只画这个节点，不带消息行那套样子，也不冒充一条消息。
   */
  slot?: ReactNode;
  sender: MessageSender;
  text: string;
  time?: string;
  status?: MessageStatus;
  statusText?: string;
  title?: string;
  isLastUserMessage?: boolean;
  actions?: MessageAction[];
  isNewDivider?: boolean;
}

export interface MessageProps {
  id?: string;
  sender?: MessageSender;
  text?: string;
  time?: string;
  status?: MessageStatus;
  statusText?: string;
  title?: string;
  isLastUserMessage?: boolean;
  actions?: MessageAction[];
  isNewDivider?: boolean;
  onAction?: (action: string | MessageAction) => void;
  className?: string;
  children?: ReactNode;
}

export interface MessageListProps {
  messages: MessageItem[];
  storageKey?: string;
  className?: string;
  onAction?: (messageId: string, action: string | MessageAction) => void;
  emptyText?: string;
  header?: ReactNode;
  footer?: ReactNode;
}

export interface MarkdownProps {
  text: string;
  className?: string;
}
