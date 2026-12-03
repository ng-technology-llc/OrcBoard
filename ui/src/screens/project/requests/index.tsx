/**
 * 项目页「你交代的事」块。读看板里 ws 对应项目的 requests，按 view.ts 分组排列。
 * 挂载点：项目页根用 import.meta.glob 挂载本目录的 index.tsx（默认导出 Block({ ws })）。
 * 「跟进」：5 秒窗口内可撤销；窗口结束后发给这个项目的领队窗格（/api/reply）。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useCallback, useEffect, useRef, useState } from 'react';
import { useBoard } from '../../../api/board';
import { replyAction } from '../../../actions/reply';
import { RequestRow, type FollowUpView } from './Row';
import {
  absentLine,
  canFollowUp,
  countText,
  errorLine,
  followUpText,
  groupRows,
  groupOfRow,
  SEG_LIMIT,
  leadPaneOf,
  requestsOf,
  stampText,
  type ReqGroup,
  type RequestsView,
} from './view';
import './requests.css';

export interface BlockProps {
  ws: string;
}

/** 5 秒撤销窗口（旧页面 ANSWER_UNDO_MS 的值） */
export const FOLLOW_UP_UNDO_MS = 5000;

const EMPTY_FU: FollowUpView = { open: false, phase: 'idle', recoverText: '', recoverKey: 0 };

interface PendingSend {
  timer: ReturnType<typeof setTimeout>;
  pane: string;
  /** 发给领队的整句 */
  text: string;
  /** 用户自己写的话，撤销或失败时还原到框里 */
  words: string;
}

/** 「跟进」的状态按行存放，由块持有，轮询刷新不丢 */
function useFollowUps(ws: string) {
  const [state, setState] = useState<Record<string, FollowUpView>>({});
  const pendingRef = useRef<Map<string, PendingSend>>(new Map());

  const patch = useCallback((id: string, next: Partial<FollowUpView>) => {
    setState((prev) => {
      const cur = prev[id] ?? EMPTY_FU;
      return { ...prev, [id]: { ...cur, ...next } };
    });
  }, []);

  const toggle = useCallback(
    (id: string) => {
      setState((prev) => {
        const cur = prev[id] ?? EMPTY_FU;
        return { ...prev, [id]: { ...cur, open: !cur.open, phase: 'idle', error: undefined } };
      });
    },
    [],
  );

  const close = useCallback((id: string) => patch(id, { open: false }), [patch]);

  /** 发出前的真实发送：只在窗口结束时调用一次 */
  const deliver = useCallback(
    async (id: string) => {
      const job = pendingRef.current.get(id);
      pendingRef.current.delete(id);
      if (!job) return;
      try {
        const send = replyAction.run;
        if (!send) throw new Error('暂不能发送');
        await send({ pane: job.pane, text: job.text });
        patch(id, { phase: 'sent', open: false, recoverText: '', error: undefined });
      } catch (err) {
        const reason = err instanceof Error && err.message ? err.message : '请稍后重试';
        patch(id, {
          phase: 'idle',
          open: true,
          recoverText: job.words,
          recoverKey: Date.now(),
          error: `发送失败：${reason}`,
        });
      }
    },
    [patch],
  );

  /** 提交：进入 5 秒窗口，窗口内可撤销 */
  const queue = useCallback(
    (id: string, pane: string, text: string, words: string) => {
      const existing = pendingRef.current.get(id);
      if (existing) clearTimeout(existing.timer);
      const timer = setTimeout(() => void deliver(id), FOLLOW_UP_UNDO_MS);
      pendingRef.current.set(id, { timer, pane, text, words });
      patch(id, { phase: 'pending', open: false, error: undefined });
    },
    [deliver, patch],
  );

  /** 撤销：不发出任何请求，话还原到框里 */
  const undo = useCallback(
    (id: string) => {
      const job = pendingRef.current.get(id);
      if (!job) return;
      clearTimeout(job.timer);
      pendingRef.current.delete(id);
      patch(id, { phase: 'idle', open: true, recoverText: job.words, recoverKey: Date.now(), error: undefined });
    },
    [patch],
  );

  // 卸载或换项目时，5 秒窗口里还没发出的话不能丢：当场发给它原来的领队窗格（job 里记着窗格），
  // 本块已不在，发不出去也没处写原因，只在控制台留一条。状态清空，免得新项目里还显示旧项目的「5 秒后发出」。
  useEffect(() => {
    const jobs = pendingRef.current;
    return () => {
      const send = replyAction.run;
      for (const job of jobs.values()) {
        clearTimeout(job.timer);
        if (send) {
          void send({ pane: job.pane, text: job.text }).catch((err: unknown) => {
            console.error('跟进发送失败', err);
          });
        }
      }
      jobs.clear();
      setState({});
    };
  }, [ws]);

  return { state, toggle, close, queue, undo };
}

function openHomeAnswer(q: string): void {
  window.location.hash = '#home';
  const started = Date.now();
  const wait = (): void => {
    const card = document.querySelector<HTMLElement>(`[data-answer-q="${CSS.escape(q)}"]`)
      ?? document.querySelector<HTMLElement>('.global-answer');
    if (card) {
      card.scrollIntoView({ block: 'center' });
      return;
    }
    if (Date.now() - started < 1500) setTimeout(wait, 50);
  };
  setTimeout(wait, 50);
}

interface GroupProps {
  group: ReqGroup;
  req: RequestsView;
  now: number;
  open: Set<string>;
  relOpen: Set<string>;
  foldOpen: boolean;
  onToggleFold: () => void;
  /** 「其余 N 项」点开了没有（超出上限的那几条） */
  moreOpen: boolean;
  onToggleMore: () => void;
  onToggleRow: (id: string) => void;
  onToggleRelated: (id: string) => void;
  offline: boolean;
  leadWorking: boolean;
  pane: string | null;
  followUps: ReturnType<typeof useFollowUps>;
}

function GroupView(props: GroupProps): React.JSX.Element {
  const { group, now } = props;
  // 展开的段只露上限条数，其余收进「其余 N 项 ▸」；折起的段点开后全列（它本身就是折叠入口）
  const capped = !group.folded && !props.moreOpen ? group.rows.slice(0, SEG_LIMIT) : group.rows;
  const rest = group.folded ? 0 : group.rows.length - SEG_LIMIT;
  const items = (
    <ul className="owner-req-list">
      {capped.map((r) => {
        const gid = groupOfRow(r, now);
        const fu = props.followUps.state[r.id] ?? EMPTY_FU;
        return (
          <RequestRow
            key={r.id}
            row={r}
            group={gid}
            req={props.req}
            now={now}
            open={props.open.has(r.id)}
            relOpen={props.relOpen.has(r.id)}
            offline={props.offline}
            leadWorking={props.leadWorking}
            followUpAllowed={canFollowUp(gid, props.pane)}
            followUp={fu}
            onToggle={() => props.onToggleRow(r.id)}
            onToggleRelated={() => props.onToggleRelated(r.id)}
            onFollowUpEntry={() => props.followUps.toggle(r.id)}
            onFollowUpQueue={(words) => {
              if (props.pane) props.followUps.queue(r.id, props.pane, followUpText(r, words), words);
            }}
            onFollowUpUndo={() => props.followUps.undo(r.id)}
            onFollowUpClose={() => props.followUps.close(r.id)}
            onOpenHomeAnswer={openHomeAnswer}
          />
        );
      })}
    </ul>
  );

  if (!group.folded) {
    return (
      <div className="owner-req-group" data-req-group={group.id}>
        <h4>{`${group.title} ${group.rows.length}`}</h4>
        {items}
        {rest > 0 ? (
          <button
            type="button"
            className="owner-req-more"
            data-req-more={group.id}
            aria-expanded={props.moreOpen}
            onClick={(e) => {
              // WebKit 点按钮不给它焦点：手动放回来，展开、收起后焦点都留在这个按钮上
              e.currentTarget.focus();
              props.onToggleMore();
            }}
          >
            {props.moreOpen ? '收起' : `其余 ${rest} 项`}
          </button>
        ) : null}
      </div>
    );
  }
  return (
    <div className="owner-req-group" data-req-group={group.id}>
      <button
        type="button"
        className="owner-req-fold"
        aria-expanded={props.foldOpen}
        onClick={(e) => {
          e.currentTarget.focus();
          props.onToggleFold();
        }}
      >
        {`${group.title} ${group.rows.length} 项`}
      </button>
      {props.foldOpen ? items : null}
    </div>
  );
}

export default function Block(props: BlockProps): React.JSX.Element | null {
  const { data, isDisconnected } = useBoard();
  const project = data?.board?.projects.find((p) => p.id === props.ws) ?? null;
  const [open, setOpen] = useState<Set<string>>(() => new Set());
  const [relOpen, setRelOpen] = useState<Set<string>>(() => new Set());
  const [foldOpen, setFoldOpen] = useState<Set<string>>(() => new Set());
  const [moreOpen, setMoreOpen] = useState<Set<string>>(() => new Set());
  const followUps = useFollowUps(props.ws);

  if (!project) return null;

  const req = requestsOf(project);
  const now = Date.now();
  const offline = isDisconnected;
  const pane = req ? leadPaneOf(project, req) : project.lead?.pane ?? null;
  const leadWorking = project.lead?.status === 'working';

  const toggle = (set: Set<string>, id: string): Set<string> => {
    const next = new Set(set);
    if (next.has(id)) next.delete(id);
    else next.add(id);
    return next;
  };

  const rows = req?.rows ?? [];
  const groups = req ? groupRows(rows, now) : [];
  const unreadable = Boolean(req?.error) && !req?.stale;
  const error = req ? errorLine(req, now) : '';
  const absent = absentLine(req);

  return (
    <section className="owner-requests card" data-stage="owner-asks" aria-label="需求">
      <div className="owner-req-head-row">
        <h3 className="heading">需求</h3>
        {req && !unreadable ? <span className="ct">{countText(req)}</span> : null}
        {req ? <span className="owner-req-stamp meta">{stampText(req, now)}</span> : null}
      </div>
      {error ? (
        <p className="owner-req-error" role="status">
          {error}
        </p>
      ) : null}
      {absent ? <p className="none meta">{absent}</p> : null}
      {req && !unreadable && rows.length === 0 && !req.error ? (
        <p className="none meta">领队未记录需求</p>
      ) : null}
      {req && !unreadable
        ? groups.map((g) => (
            <GroupView
              key={g.id}
              group={g}
              req={req}
              now={now}
              open={open}
              relOpen={relOpen}
              foldOpen={foldOpen.has(g.id)}
              onToggleFold={() => setFoldOpen((s) => toggle(s, g.id))}
              moreOpen={moreOpen.has(g.id)}
              onToggleMore={() => setMoreOpen((s) => toggle(s, g.id))}
              onToggleRow={(id) => setOpen((s) => toggle(s, id))}
              onToggleRelated={(id) => setRelOpen((s) => toggle(s, id))}
              offline={offline}
              leadWorking={leadWorking}
              pane={pane}
              followUps={followUps}
            />
          ))
        : null}
    </section>
  );
}
