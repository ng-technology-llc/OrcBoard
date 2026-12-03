/**
 * 项目页「工单进度」（一张卡片）：四个数一行（下面不写等式，#1549）、五个分组（最近完成、待你决定、待你操作、进行中、未开始）、工单行和展开的详情。
 * 数取自 model/counts.ts；行的内容来自看板的 glance，整理在 ledger.ts。
 * 点行（或在行上按回车）展开详情，地址写成 `#<项目>/<工单号>`；Esc 关掉详情，焦点回到那一行。
 * 不变式：没有类型断言（as const 除外）；画面不引用别的画面。
 */

import { useCallback, useState, type JSX, type KeyboardEvent } from 'react';
import { countsOf } from '../../model/counts';
import type { Board, Project } from '../../api/types';
import { writeLeadCompose } from '../../api/storage';
import { Text } from '../../parts/Text';
import { MachineTag, type MachineTagRow } from '../../parts/tags/MachineTag';
import { useRegisterLayer } from '../../ui/Layers';
import {
  buildLedger,
  askLeadText,
  issuesHref,
  looseWorkers,
  type LedgerEntry,
  type LedgerGroup,
  type LedgerKey,
  type LedgerLooseWorker,
  type LedgerWindow,
} from './ledgerModel';
import { AskPanel } from './AskPanel';
import { detailWorker, openDetail } from './detailLink';
import { SEG_LIMIT } from './requests/view';
import './ledger.css';

export interface LedgerProps {
  project: Project;
  board: Board | null | undefined;
  /** 地址里 `#<项目>/<行>` 的行：有就展开那一张工单 */
  row: string | undefined;
  disabled: boolean;
}

const OFFLINE_REASON = '无法连接看板服务，暂不能操作';

function entryTitle(entry: LedgerEntry): string {
  return [entry.plain, entry.title, entry.url].filter((s): s is string => Boolean(s)).join('\n');
}

function askLine(entry: LedgerEntry): string | null {
  if (!entry.ask) return null;
  return entry.ask.startsWith('要你决定') ? entry.ask : `要你决定：${entry.ask}`;
}

function windowStatus(w: LedgerWindow): string {
  return w.waiting > 0 ? `在等后台任务（${w.waiting} 个）` : w.status; // copy-ok: 验收判据原文
}

/** 窗口对应的工人行（按窗格到项目的工人里取）：远程 agent 的名字后面带机器名标签（#2616） */
function machineRowOf(project: Project, pane: string | null): MachineTagRow | null {
  if (pane === null) return null;
  const agent = project.all_agents.find((a) => a.pane === pane);
  return agent?.remote ? agent : null;
}

function WindowLine({ w, project }: { w: LedgerWindow; project: Project }): JSX.Element {
  const live = w.status === '正在进行' && w.waiting === 0;
  const pane = w.pane;
  const remote = machineRowOf(project, pane);
  return (
    <li className="ledger-window" data-window={w.name}>
      <button
        type="button"
        className="ledger-mono ledger-who"
        disabled={pane === null}
        onClick={() => {
          if (pane !== null) openDetail(detailWorker(pane));
        }}
      >
        {remote ? (
          <span className="mtag-group">
            <Text>{w.name}</Text>
            <MachineTag row={remote} />
          </span>
        ) : (
          <Text>{w.name}</Text>
        )}
      </button>
      {w.role ? ` · ${w.role}` : ''}
      {' · '}
      <Text className={live ? 'ledger-state ledger-state--doing' : 'ledger-state'}>
        {windowStatus(w)}
      </Text>
      {w.model ? ` · ${w.model}` : ''}
    </li>
  );
}

function LooseLine({ w }: { w: LedgerLooseWorker }): JSX.Element {
  return (
    <li className="ledger-window ledger-loose" data-loose={w.name}>
      <Text className="ledger-mono">{w.name}</Text>
      {'：'}
      <Text>{w.title}</Text>
      {' · '}
      <Text className="ledger-state ledger-state--doing">
        {w.waiting > 0 ? `在等后台任务（${w.waiting} 个）` : '正在进行'}{/* copy-ok: 验收判据原文 */}
      </Text>
      {w.model ? ` · ${w.model}` : ''}
    </li>
  );
}

interface EntryRowProps {
  group: LedgerGroup;
  entry: LedgerEntry;
  ws: string;
  project: Project;
  answering: boolean;
  onAnswer: (entry: LedgerEntry | null) => void;
  open: boolean;
  disabled: boolean;
  onToggle: (entry: LedgerEntry) => void;
}

function EntryRow({ group, entry, ws, project, answering, onAnswer, open, disabled, onToggle }: EntryRowProps): JSX.Element {
  const ask = askLine(entry);
  const toggle = useCallback(() => onToggle(entry), [onToggle, entry]);
  const onKey = useCallback(
    (e: KeyboardEvent<HTMLElement>) => {
      if (e.target !== e.currentTarget) return;
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        toggle();
      }
    },
    [toggle],
  );

  function go(): void {
    if (entry.action === '去回答') { // copy-ok: 协议字段取值匹配
      onAnswer(answering ? null : entry);
      return;
    }
    // 问领队：把要问的话写进领队输入框的草稿（不发送），到了领队页就预填、光标进去
    const pane = project.lead?.pane ?? '';
    if (pane && entry.number !== null) writeLeadCompose(pane, askLeadText(entry));
    window.location.hash = `#leads/${encodeURIComponent(ws)}`;
  }

  return (
    <li
      className={`ledger-row ledger-row--${group.key}${open ? ' ledger-row--open' : ''}`}
      data-ledger-row={entry.number ?? ''}
    >
      <div
        className="ledger-head"
        role="button"
        tabIndex={0}
        aria-expanded={open}
        title={entryTitle(entry)}
        onClick={toggle}
        onKeyDown={onKey}
      >
        <span className="ledger-mark" aria-hidden="true">
          {group.mark}
        </span>
        <span className="ledger-main">
          <span className="ledger-line">
            {entry.number !== null ? <span className="ledger-num">#{entry.number}</span> : null}
            <Text className="ledger-title">{entry.title}</Text>
          </span>
          {/* 最近完成只留 ✓ 和标题：不写「已关闭」（#1549） */}
          {group.key === 'closed' ? null : (
            <Text className={`ledger-stage ledger-stage--${group.key}`}>{entry.stage}</Text>
          )}
          {ask ? (
            <span className="ledger-ask">
              <Text>{ask}</Text>
            </span>
          ) : null}
          {entry.waitingTexts.map((text, i) => (
            <span className="ledger-wait" key={`${text}-${i}`}>
              <span className="ledger-tag">待办</span> <Text>{text}</Text>
            </span>
          ))}
          {entry.relay ? (
            <span className="ledger-relay">
              <Text>{entry.relay}</Text>
            </span>
          ) : null}
        </span>
        {entry.action ? (
          <button
            type="button"
            className="ledger-action"
            disabled={disabled}
            title={disabled ? OFFLINE_REASON : undefined}
            onClick={(e) => {
              e.stopPropagation();
              go();
            }}
            onKeyDown={(e) => e.stopPropagation()}
          >
            {entry.action}
          </button>
        ) : null}
      </div>
      {entry.windows.length > 0 ? (
        <ul className="ledger-windows">
          {entry.windows.map((w) => (
            <WindowLine key={w.key} w={w} project={project} />
          ))}
        </ul>
      ) : null}
      {answering ? <AskPanel project={project} askId={entry.askId} offline={disabled} /> : null}
      {open ? (
        <aside className="ledger-detail" aria-label="工单详情" data-ledger-detail={entry.number ?? ''}>
          <h3 className="ledger-detail-title">
            {entry.number !== null ? <span className="ledger-num">#{entry.number}</span> : null}{' '}
            <Text>{entry.title}</Text>
          </h3>
          {entry.plain ? (
            <p>
              <Text>{entry.plain}</Text>
            </p>
          ) : null}
          <p>
            <Text>{entry.stage}</Text>
          </p>
          {entry.url ? (
            <p>
              <a href={entry.url} target="_blank" rel="noreferrer">
                在 GitHub 上打开 ↗
              </a>
            </p>
          ) : null}
        </aside>
      ) : null}
    </li>
  );
}

function groupHeading(group: LedgerGroup): JSX.Element {
  const label = `${group.title} ${group.entries.length + group.more}`;
  const linked: ReadonlySet<LedgerKey> = new Set<LedgerKey>(['you', 'doing', 'nobody']);
  return (
    <h3 className="ledger-group-title">
      <span className="ledger-mark" aria-hidden="true">
        {group.mark}
      </span>
      {linked.has(group.key) || group.key === 'closed' ? (
        <a href={group.href} className="ledger-group-link">
          {label}
        </a>
      ) : (
        <span>{label}</span>
      )}
    </h3>
  );
}

export function Ledger({ project, board, row, disabled }: LedgerProps): JSX.Element | null {
  const [answerKey, setAnswerKey] = useState<string | null>(null);
  const [moreOpen, setMoreOpen] = useState<ReadonlySet<LedgerKey>>(() => new Set());
  const toggleMore = useCallback((key: LedgerKey) => {
    setMoreOpen((prev) => {
      const next = new Set(prev);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }, []);
  const ws = project.id;
  const groups = buildLedger(project);
  const loose = looseWorkers(project);
  const counts = countsOf(board).byProject[ws];

  const close = useCallback(() => {
    const opened = row;
    window.location.hash = `#${encodeURIComponent(ws)}`;
    if (opened) {
      requestAnimationFrame(() => {
        document
          .querySelector<HTMLElement>(`[data-ledger-row="${CSS.escape(opened)}"] .ledger-head`)
          ?.focus();
      });
    }
  }, [row, ws]);

  useRegisterLayer({ id: 'project-ledger-detail', isOpen: Boolean(row), close });

  const toggle = useCallback(
    (entry: LedgerEntry) => {
      const id = entry.number === null ? '' : String(entry.number);
      if (!id) return;
      window.location.hash = row === id ? `#${encodeURIComponent(ws)}` : `#${encodeURIComponent(ws)}/${id}`;
    },
    [row, ws],
  );

  if (!project.glance || !project.repo) return null;

  const waitingCount = groups.find((g) => g.key === 'waiting')?.entries.length ?? 0;
  const stats: { key: string; label: string; value: number; tone: string }[] = [
    { key: 'you', label: '待你决定', value: Math.max(0, (counts?.youIssues ?? 0) - waitingCount), tone: 'you' },
    { key: 'doing', label: '进行中', value: counts?.doingIssues ?? 0, tone: 'doing' },
    { key: 'nobody', label: '未开始', value: counts?.nobodyIssues ?? 0, tone: 'nobody' },
    { key: 'closed', label: '近 7 天完成', value: counts?.closedIssues ?? 0, tone: 'closed' },
  ];
  const visible = groups.filter((g) => g.entries.length > 0 || g.more > 0);

  return (
    <section className="ledger card" data-ledger="" aria-labelledby="ledger-title">
      <h2 id="ledger-title" className="ledger-title-h">
        工单进度
      </h2>
      <ul className="ledger-stats" data-ledger-stats="">
        {stats.map((s) => {
          const body = (
            <>
              <span className={`ledger-stat-num ledger-stat-num--${s.tone}`} data-stat-num={s.key}>
                {s.value}
              </span>
              <span className="ledger-stat-label">
                <Text>{s.label}</Text>
              </span>
            </>
          );
          return (
            <li
              key={s.key}
              data-stat={s.key}
              className={s.value === 0 ? 'ledger-stat ledger-stat--zero' : 'ledger-stat'}
            >
              {s.key === 'closed' ? (
                <a className="ledger-stat-link" href={issuesHref(ws, 'closed')}>
                  {body}
                </a>
              ) : (
                body
              )}
            </li>
          );
        })}
      </ul>
      {visible.map((group) => {
        // 每段只露上限条数，其余在原位点开（「其余 N 项 ▸」）；后台只给前几条，再往后的在工单页（#1563、#1656）。
        // 地址里打开的那一张总是露出来，免得详情藏在收起的部分里
        const expanded = moreOpen.has(group.key);
        const openIndex = group.entries.findIndex((e) => row !== undefined && e.number !== null && String(e.number) === row);
        const shown = expanded ? group.entries : group.entries.filter((_, i) => i < SEG_LIMIT || i === openIndex);
        const hidden = group.entries.length - shown.length;
        const rest = hidden + group.more;
        return (
        <div className="ledger-group" data-ledger-group={group.key} key={group.key}>
          {groupHeading(group)}
          <ul className="ledger-list">
            {shown.map((entry) => (
              <EntryRow
                key={entry.key}
                group={group}
                entry={entry}
                ws={ws}
                project={project}
                answering={answerKey === entry.key}
                onAnswer={(e) => setAnswerKey(e ? e.key : null)}
                open={row !== undefined && entry.number !== null && String(entry.number) === row}
                disabled={disabled}
                onToggle={toggle}
              />
            ))}
            {group.key === 'doing'
              ? loose.map((w) => <LooseLine key={w.key} w={w} />)
              : null}
          </ul>
          {hidden > 0 || (expanded && group.entries.length > SEG_LIMIT) ? (
            <button
              type="button"
              className="ledger-fold"
              data-ledger-more={group.key}
              aria-expanded={expanded}
              onClick={(e) => {
                // WebKit 点按钮不给它焦点：手动放回来，展开、收起后焦点都留在这个按钮上
                e.currentTarget.focus();
                toggleMore(group.key);
              }}
            >
              {expanded ? '收起' : `其余 ${rest} 项`}
            </button>
          ) : null}
          {group.more > 0 && (expanded || hidden === 0) ? (
            <a className="ledger-more" href={group.href}>
              其余 {group.more} 项 ▸
            </a>
          ) : null}
        </div>
        );
      })}
    </section>
  );
}

export default Ledger;
