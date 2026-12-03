/**
 * 「你交代的事」的一件事：默认三行（标题、现状、进度）加「详情 ▸」；展开后是原话、领队的处理、工单等。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useEffect, useRef } from 'react';
import type { ReactNode } from 'react';
import {
  boxKind,
  issueProgressText,
  nextLine,
  progressOf,
  rowTime,
  rowTitle,
  whenText,
  type ReqGroupId,
  type ReqIssue,
  type ReqRow,
  type RequestsView,
} from './view';
import { FollowUp } from './FollowUp';
import { Text } from '../../../parts/Text';

export interface FollowUpView {
  open: boolean;
  phase: 'idle' | 'pending' | 'sent';
  recoverText: string;
  recoverKey: number;
  error?: string;
}

export interface RowProps {
  row: ReqRow;
  group: ReqGroupId;
  req: RequestsView;
  now: number;
  open: boolean;
  relOpen: boolean;
  offline: boolean;
  leadWorking: boolean;
  /** 有窗口且没做完：显示「跟进」入口 */
  followUpAllowed: boolean;
  followUp: FollowUpView;
  onToggle: () => void;
  onToggleRelated: () => void;
  onFollowUpEntry: () => void;
  onFollowUpQueue: (text: string) => void;
  onFollowUpUndo: () => void;
  onFollowUpClose: () => void;
  onOpenHomeAnswer: (q: string) => void;
}

/** 方块：做完实心，在做半实，没动空心（看板自己算） */
function Boxes({ facts }: { facts: ReqIssue[] }): ReactNode {
  return (
    <span className="owner-req-boxes" aria-hidden="true">
      {facts.map((f) => (
        <i key={f.number} className={`owner-req-box ${boxKind(f)}`} />
      ))}
    </span>
  );
}

function Progress({ row }: { row: ReqRow }): ReactNode {
  const p = progressOf(row);
  return (
    <span className="owner-req-prog">
      {p.noIssue ? null : p.boxes ? (
        <Boxes facts={row.issue_facts} />
      ) : (
        <span className="owner-req-bar" aria-hidden="true">
          <i style={{ width: `${p.barPercent}%` }} />
        </span>
      )}
      <span className="owner-req-prog-text"><Text>{p.text}</Text></span>
    </span>
  );
}

/** 「#单号 标题 · 进度话」一张单一行 */
function issueLine(f: ReqIssue): ReactNode {
  const workers = f.workers.length > 0 ? ` · ${f.workers.join('、')}` : '';
  return (
    <>
      <span className="owner-req-iss-no">#{f.number}</span>
      {f.title ? <span className="owner-req-iss-title"> <Text>{f.title}</Text></span> : null}
      <span className="owner-req-word"> · {issueProgressText(f)}{workers}</span>
    </>
  );
}

function Detail({
  row,
  group,
  req,
  now,
  relOpen,
  onToggleRelated,
  onOpenHomeAnswer,
}: Pick<RowProps, 'row' | 'group' | 'req' | 'now' | 'relOpen' | 'onToggleRelated' | 'onOpenHomeAnswer'>): React.JSX.Element {
  const r = row;
  const mine = req.mine;
  const open = r.issue_facts.filter((f) => f.state !== 'closed');
  const closed = r.issue_facts.filter((f) => f.state === 'closed');
  const waitingIssue = r.waiting_issue != null ? r.issue_facts.find((f) => f.number === r.waiting_issue) : undefined;
  const showDid = Boolean(r.did) || ['doing', 'queued', 'waiting_owner', 'awaiting_lead'].includes(r.group);
  const showReason = Boolean(r.reason) || r.group === 'unplanned' || r.group === 'declined';
  const sayWhen = whenText(r.said_at, now);
  const foot = mine
    ? `以上两句由领队于 ${whenText(req.updated_at, now) || '时间未知'} 填写`
    : '这份记录由上一任领队填写，可能已过时';
  const dataQ = r.waiting_question;

  return (
    <div className="owner-req-detail">
      <div className="owner-req-said">
        <span className="owner-req-k">你的原话</span>
        <span className="owner-req-v">
          {sayWhen ? <span className="owner-req-meta-when meta">{sayWhen} 交代</span> : null}
          <p className="owner-req-quote">{r.said}</p>
        </span>
      </div>
      {showDid ? (
        <div className="owner-req-line owner-req-extra">
          <span className="owner-req-k">领队的处理</span>
          <span className="owner-req-v">{r.did || '未开始'}</span>
        </div>
      ) : null}
      {r.result ? (
        <div className="owner-req-line owner-req-extra">
          <span className="owner-req-k">结果</span>
          <span className="owner-req-v">{r.result}</span>
        </div>
      ) : null}
      {showReason ? (
        <div className="owner-req-line owner-req-extra">
          <span className="owner-req-k">原因</span>
          <span className="owner-req-v">{r.reason || '领队未填写原因'}</span>
        </div>
      ) : null}
      {group === 'mine' && dataQ ? (
        <div className="owner-req-line owner-req-extra">
          <span className="owner-req-k">待你回答</span>
          <span className="owner-req-v">
            <button type="button" className="link owner-req-q" data-req-q={dataQ} onClick={() => onOpenHomeAnswer(dataQ)}>
              {dataQ}
            </button>
          </span>
        </div>
      ) : null}
      {group === 'queued' && r.waiting_issue != null ? (
        <div className="owner-req-line owner-req-extra">
          <span className="owner-req-k">等待</span>
          <span className="owner-req-v">
            {waitingIssue ? issueLine(waitingIssue) : <span className="owner-req-iss-no">#{r.waiting_issue}</span>}
          </span>
        </div>
      ) : null}
      {r.issue_facts.length > 0 ? (
        <div className="owner-req-line owner-req-related">
          <span className="owner-req-k">相关工单</span>
          <span className="owner-req-v">
            <span className="owner-req-hint meta">看板最新数据</span>
            {open.length > 0 ? (
              <ul className="owner-req-issues">
                {open.map((f) => (
                  <li key={f.number} className={`owner-req-iss ${boxKind(f)}`}>
                    <i className={`owner-req-box ${boxKind(f)}`} />
                    {issueLine(f)}
                  </li>
                ))}
              </ul>
            ) : null}
            {closed.length > 0 ? (
              <div className="owner-req-closed">
                <button type="button" className="link owner-req-rel-toggle" aria-expanded={relOpen} onClick={onToggleRelated}>
                  {`已完成 ${closed.length} 项`}
                </button>
                {relOpen ? (
                  <ul className="owner-req-issues">
                    {closed.map((f) => (
                      <li key={f.number} className="owner-req-iss done">
                        <i className="owner-req-box done" />
                        {issueLine(f)}
                      </li>
                    ))}
                  </ul>
                ) : null}
              </div>
            ) : null}
          </span>
        </div>
      ) : null}
      {r.mismatch ? (
        <div className="owner-req-line owner-req-extra owner-req-mismatch">
          <span className="owner-req-k">看板</span>
          <span className="owner-req-v">{r.mismatch}</span>
        </div>
      ) : null}
      <p className="owner-req-foot-note meta">{`${foot}；相关工单的状态为看板最新数据`}</p>
    </div>
  );
}

export function RequestRow(props: RowProps): React.JSX.Element {
  const { row: r, group, now, open, followUp } = props;
  const title = rowTitle(r);
  const next = nextLine(r);
  const time = rowTime(r, now);
  const flagged = Boolean(r.mismatch);
  // Esc 关框后，焦点回到打开它的「跟进」入口（框卸载后焦点不然会落到页面顶部）
  const entryRef = useRef<HTMLButtonElement | null>(null);
  const restoreFocus = useRef<boolean>(false);
  useEffect(() => {
    if (followUp.open || !restoreFocus.current) return;
    restoreFocus.current = false;
    entryRef.current?.focus();
  }, [followUp.open]);
  return (
    <li
      className={`owner-req-row${open ? ' is-open' : ''}${flagged ? ' is-mismatch' : ''}`}
      data-owner-request={r.id}
      data-group={group}
    >
      {flagged ? (
        <div className="owner-req-flagline">
          <span className="owner-req-flag" data-flag="mismatch">不一致</span>
        </div>
      ) : null}
      <div className="owner-req-head">
        <span className={`owner-req-title${title.fallback ? ' is-fallback' : ''}`}><Text>{title.text}</Text></span>
        <span className="owner-req-time">{time}</span>
      </div>
      {r.shown_now ? <p className="owner-req-now">{r.shown_now}</p> : r.state === 'handed_off' && r.handed_to ? <p className="owner-req-now">{`已转给 ${r.handed_to} 领队`}</p> : null}
      {next.kind === 'next' ? <p className="owner-req-next"><Text>{next.text}</Text></p> : null}
      {next.kind === 'gap' ? <p className="owner-req-gap"><Text>{next.text}</Text></p> : null}
      <div className="owner-req-foot">
        <Progress row={r} />
        <button
          type="button"
          className="link owner-req-toggle"
          aria-expanded={open}
          onClick={props.onToggle}
        >
          {open ? '收起 ▾' : '详情 ▸'}
        </button>
        {props.followUpAllowed ? (
          <button
            ref={entryRef}
            type="button"
            className="link owner-req-fu-entry"
            aria-expanded={followUp.open}
            onClick={props.onFollowUpEntry}
          >
            跟进
          </button>
        ) : null}
        {followUp.phase === 'sent' ? <span className="owner-req-fu-done meta">已发送给领队</span> : null}
      </div>
      {props.followUpAllowed && followUp.open ? (
        <FollowUp
          rowId={r.id}
          title={title.text.replace(/^「([\s\S]*)」$/, '$1')}
          leadWorking={props.leadWorking}
          offline={props.offline}
          onQueue={props.onFollowUpQueue}
          recoverText={followUp.recoverText}
          recoverKey={followUp.recoverKey}
          error={followUp.error}
          onClose={() => {
            restoreFocus.current = true;
            props.onFollowUpClose();
          }}
        />
      ) : null}
      {followUp.phase === 'pending' ? (
        <div className="owner-req-fu-wait meta" role="status">
          <span>5 秒后发出给领队</span>
          <button type="button" className="link owner-req-fu-undo" onClick={props.onFollowUpUndo}>
            撤销
          </button>
        </div>
      ) : null}
      {open ? (
        <Detail
          row={r}
          group={group}
          req={props.req}
          now={now}
          relOpen={props.relOpen}
          onToggleRelated={props.onToggleRelated}
          onOpenHomeAnswer={props.onOpenHomeAnswer}
        />
      ) : null}
    </li>
  );
}

export default RequestRow;
