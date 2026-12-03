/**
 * 答题卡收起后的一行：发送中、待领队确认、不回答、终端先答
 *
 * 只负责显示，动作由调用方给。不变式：没有类型断言（as const 除外）。
 */

import type { ReactElement, Ref } from 'react';
import { Text } from '../../parts/Text';
import { TimeText } from '../../parts/words/TimeText';
import { spanText } from './ask-model';

interface RowShellProps {
  title: string;
  state: 'sending' | 'answered' | 'dismissed' | 'sent' | 'terminal';
  rowRef: Ref<HTMLElement>;
  offline: boolean;
  children: ReactElement | ReactElement[];
}

function RowShell({ title, state, rowRef, offline, children }: RowShellProps): ReactElement {
  return (
    <article
      ref={rowRef}
      className={`ask-card ask-row${offline ? ' ask-card--offline' : ''}`}
      data-state={state}
      tabIndex={-1}
    >
      <Text as="h3" className="ask-row__title">{title}</Text>
      {children}
    </article>
  );
}

export interface SendingRowProps {
  title: string;
  /** 已回答「X」「已选择「X」」里的动词 */
  verb: '回答' | '选择';
  label: string;
  at: number;
  offline: boolean;
  rowRef: Ref<HTMLElement>;
  onWithdraw: () => void;
}

/** 已回答「X」· ✻ 发送中 · 10:42 · 撤回 */
export function SendingRow(props: SendingRowProps): ReactElement {
  const { title, verb, label, at, offline, rowRef, onWithdraw } = props;
  return (
    <RowShell title={title} state="sending" rowRef={rowRef} offline={offline}>
      <p className="ask-row__meta">
        <span className="ask-row__said">已{verb}「<Text>{label}</Text>」</span>
        <span className="ask-row__state">✻ 发送中</span>
        <TimeText at={at} className="ask-row__time" />
      </p>
      <span className="ask-row__actions">
        <button type="button" className="ask-btn ask-btn--link" onClick={onWithdraw}>撤回</button>
      </span>
    </RowShell>
  );
}

export interface AnsweredRowProps {
  title: string;
  /** 题面的问句；和标题不同时在标题下写一句 */
  question: string | null;
  /** 已回答的内容，没有就不写 */
  answerText: string | null;
  /** 后台报「等待领队确认」：写成上次发出的回答 */
  confirming: boolean;
  stateWord: string;
  deliveredAt: string | null;
  waitedMinutes: number | null;
  showNudge: boolean;
  /** 按钮写成「催领队确认（超过 30 分钟）」 */
  nudgeWithAge?: boolean;
  nudgePending: boolean;
  /** 刚催过：按钮暂时停用 */
  nudgeLocked: boolean;
  /** 撤回被拒时的一句话 */
  notice: string | null;
  offline: boolean;
  rowRef: Ref<HTMLElement>;
  onReanswer: () => void;
  onNudge: () => void;
}

/** ○ 待领队确认 · 10:42 送达 · 领队未确认，已等待 45 分钟 ｜ 重新回答 催领队确认 */
export function AnsweredRow(props: AnsweredRowProps): ReactElement {
  const { title, question, answerText, confirming, stateWord, deliveredAt, waitedMinutes, showNudge, nudgeWithAge = false, nudgePending, nudgeLocked, notice, offline, rowRef } = props;
  return (
    <RowShell title={title} state="answered" rowRef={rowRef} offline={offline}>
      <>
      {question && question !== title ? <span className="ask-row__question"><Text>{question}</Text></span> : null}
      <p className="ask-row__meta">
        {answerText ? (
          <span className="ask-row__said">
            {confirming ? '上次发出的回答：' : '已回答「'}
            <Text>{answerText}</Text>
            {confirming ? '' : '」'}
          </span>
        ) : null}
        <span className="ask-row__state">{stateWord}</span>
        {deliveredAt ? <TimeText at={deliveredAt} suffix=" 送达" className="ask-row__time" /> : null}
        {waitedMinutes !== null && waitedMinutes >= 1 ? (
          <span className="ask-row__wait">领队未确认，已等待 {spanText(waitedMinutes)}</span>
        ) : null}
        {notice ? <span className="ask-row__wait" role="status">{notice}</span> : null}
        {nudgePending ? <span className="ask-row__wait">已催领队确认 · 发送中</span> : null}
      </p>
      <span className="ask-row__actions">
        <button type="button" className="ask-btn" onClick={props.onReanswer} disabled={offline}>重新回答</button>
        {showNudge ? (
          <button
            type="button"
            className="ask-btn"
            onClick={props.onNudge}
            disabled={offline || nudgeLocked}
          >
            {nudgeWithAge ? '催领队确认（超过 30 分钟）' : '催领队确认'}
          </button>
        ) : null}
      </span>
      </>
    </RowShell>
  );
}

export interface DismissedRowProps {
  title: string;
  /** 「请领队按建议办」或「请领队自行决定」 */
  said: string;
  /** 已送达的时刻；发送中时为 null */
  sentAt: number | null;
  sending: boolean;
  offline: boolean;
  rowRef: Ref<HTMLElement>;
  onWithdraw: () => void;
  onRestore: () => void;
}

/** 不回答，请领队按建议办 · ✓ 已送达 · 10:42 · 恢复 */
export function DismissedRow(props: DismissedRowProps): ReactElement {
  const { title, said, sentAt, sending, offline, rowRef } = props;
  return (
    <RowShell title={title} state="dismissed" rowRef={rowRef} offline={offline}>
      <p className="ask-row__meta">
        <span className="ask-row__said">不回答，{said}</span>
        <span className="ask-row__state">{sending ? '✻ 发送中' : '✓ 已送达'}</span>
        {sentAt !== null ? <TimeText at={sentAt} className="ask-row__time" /> : null}
      </p>
      <span className="ask-row__actions">
        {sending ? (
          <button type="button" className="ask-btn ask-btn--link" onClick={props.onWithdraw}>撤回</button>
        ) : (
          <button type="button" className="ask-btn ask-btn--link" onClick={props.onRestore} disabled={offline}>
            恢复
          </button>
        )}
      </span>
    </RowShell>
  );
}

export interface TerminalRowProps {
  title: string;
  /** 后台给的原因：「终端已先回答：…」，照原样写 */
  reason: string;
  offline: boolean;
  rowRef: Ref<HTMLElement>;
}

/** 终端已先回答：Which fruit?：Apple（钩子题，Owner 的答案没用上：卡在一段时间内留着，说明为什么） */
export function TerminalRow(props: TerminalRowProps): ReactElement {
  const { title, reason, offline, rowRef } = props;
  return (
    <RowShell title={title} state="terminal" rowRef={rowRef} offline={offline}>
      <p className="ask-row__meta">
        <span className="ask-row__said"><Text>{reason}</Text></span>
      </p>
    </RowShell>
  );
}
