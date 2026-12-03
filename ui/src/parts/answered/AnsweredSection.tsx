import React from 'react';
import type { ReactNode } from 'react';
import { Text } from '../Text';
import { StatusWord } from '../words/StatusWord';
import { TimeText } from '../words/TimeText';
import { GroupedList } from '../list/GroupedList';
import { Row } from '../list/Row';
import type { ListGroup } from '../list/types';
import './answered.css';

/**
 * 已回答段：答完的题收成一行，按阶段写「发送中 / 待送达 / 待领队确认」。
 * 不回答的题单列一段，写「不回答，已请领队定」。
 * 两段只列出，不带按钮：重新回答、催领队确认、恢复在首页和聊天页的答题卡上（docs/design/inbox.md）。
 * 段默认折起，写成「○ 已回答，待领队确认 N 项 ▸」。
 * 已回答、不回答各折成一行。
 */

export type AnsweredPhase = 'sending' | 'queued' | 'awaiting-lead';

export interface AnsweredItem {
  id: string;
  /** 问题原文 */
  question: string;
  /** 选中的选项，或自行填写的字 */
  answer: string;
  /** 发出的时刻（ISO），显示为「10:42」 */
  at: string | null;
  phase: AnsweredPhase;
  /** 送达的时刻（ISO），待领队确认时显示为「10:42 送达」 */
  deliveredAt?: string | null;
  /** 送达超过 30 分钟，可以催领队确认（催的按钮在答题卡上，本段不画） */
  canNudge?: boolean;
}

export interface DismissedItem {
  id: string;
  question: string;
  /** 告诉领队的时刻（ISO） */
  at: string | null;
}

export interface AnsweredSectionProps {
  answered: AnsweredItem[];
  dismissed: DismissedItem[];
  /** 画面标识，用于展开记忆的命名空间 */
  screenId?: string;
  /** 断线（收件箱照传；本段不画按钮，目前不用） */
  offline?: boolean;
  sectionTitle?: ReactNode;
  className?: string;
}

function AnsweredStatus({ item }: { item: AnsweredItem }): React.JSX.Element {
  if (item.phase === 'sending') {
    return (
      <span className="answered__status">
        <StatusWord status={{ tone: 'doing', mark: '✻', word: '发送中' }} />
        {item.at ? <TimeText at={item.at} prefix=" · " /> : null}
      </span>
    );
  }
  if (item.phase === 'queued') {
    return (
      <span className="answered__status">
        <StatusWord status="待送达" />
        {item.at ? <TimeText at={item.at} prefix=" · " /> : null}
      </span>
    );
  }
  return (
    <span className="answered__status">
      <StatusWord status="待领队确认" />
      {item.deliveredAt ? <TimeText at={item.deliveredAt} prefix=" · " suffix=" 送达" /> : null}
    </span>
  );
}

function AnsweredRowView({ item, screenId }: { item: AnsweredItem; screenId?: string }): React.JSX.Element {
  return (
    <Row
      id={item.id}
      screenId={screenId}
      title={`已回答「${item.answer}」`}
      status={<AnsweredStatus item={item} />}
      details={<Text as="p" className="answered__question">{item.question}</Text>}
    />
  );
}

function DismissedRowView({ item, screenId }: { item: DismissedItem; screenId?: string }): React.JSX.Element {
  return (
    <Row
      id={item.id}
      screenId={screenId}
      title={<Text>{item.question}</Text>}
      status={
        <span className="answered__status">
          <StatusWord status="不回答，已请领队定" />
          {item.at ? <TimeText at={item.at} prefix=" · " /> : null}
        </span>
      }
    />
  );
}

export function AnsweredSection({
  answered,
  dismissed,
  screenId = 'answered',
  sectionTitle,
  className = '',
}: AnsweredSectionProps): React.JSX.Element {
  const groups: ListGroup<AnsweredItem | DismissedItem>[] = [
    {
      id: 'answered-confirm',
      title: '已回答，待领队确认',
      mark: '○',
      items: answered,
      defaultOpen: false,
      renderItem: (item) =>
        'phase' in item ? (
          <AnsweredRowView item={item} screenId={screenId} />
        ) : null,
    },
    {
      id: 'answered-dismissed',
      title: '不回答的问题',
      mark: '–',
      items: dismissed,
      defaultOpen: false,
      renderItem: (item) =>
        'phase' in item ? null : (
          <DismissedRowView item={item} screenId={screenId} />
        ),
    },
  ];

  return (
    <GroupedList<AnsweredItem | DismissedItem>
      screenId={screenId}
      sectionTitle={sectionTitle}
      groups={groups}
      empty={<Text>没有已回答或不回答的问题</Text>}
      className={`answered ${className}`}
    />
  );
}

export default AnsweredSection;
