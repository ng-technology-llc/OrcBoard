/**
 * 首页「上次查看之后」完成的事、无人处理的异常、领队新回复、进行中（#1650）
 *
 * 样稿 A：这些不再是右栏里各自带区标题的一块，而是卡下那组可点的行展开后的内容（HomeRows）；
 * 宽屏右列（≥1280）的「上次查看之后」露最近 3 项完成（HomeDoneList 带区名）。
 * 每块只管列出来，展开与否由 HomeRight 的行决定。
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import React from 'react';
import { clock } from '../../model/time';
import { Text } from '../../parts/Text';
import { useWidth } from '../../ui/useWidth';
import type {
  HomeDoneItem,
  HomeAnomalyItem,
  HomeLeadReplyItem,
  HomeDoingItem,
} from './home-types';

/** 完成的事露几项，其余收进「其余 N 项 ▸」（样稿 A 宽屏右列露 3 项） */
export const DONE_SHOWN = 3;

/** 窄于 1024（同手机整页的分界）的领队链接直接进手机整页 #leads/<项目>（#1622） */
function useLeadHref(): (projectId: string) => string {
  const { isNarrow } = useWidth();
  return (projectId) =>
    isNarrow ? `#leads/${encodeURIComponent(projectId)}` : `#workbench?ws=${encodeURIComponent(projectId)}`;
}

/** 一段清单末尾的「其余 N 项 ▸」／「收起 ▾」：点开收起焦点留在它上面 */
export function MoreToggle({
  open,
  restText,
  onToggle,
}: {
  open: boolean;
  restText: string;
  onToggle: () => void;
}): React.JSX.Element {
  return (
    <li>
      <button type="button" className="home-fold-btn" aria-expanded={open} onClick={onToggle}>
        {open ? '收起' : restText}{' '}
        <span className="home-fold-arrow">{open ? '▾' : '▸'}</span>
      </button>
    </li>
  );
}

export interface HomeDoneListProps {
  sinceMs: number;
  doneItems: HomeDoneItem[];
  open: boolean;
  onToggle: () => void;
  /** 宽屏右列：区名「上次查看之后」在卡外上方；手机是行展开后的内容，不再写区名 */
  titled?: boolean;
}

/** 上次查看之后完成的事：露 3 项，其余收进「其余 N 项 ▸」 */
export function HomeDoneList({
  sinceMs,
  doneItems,
  open,
  onToggle,
  titled = false,
}: HomeDoneListProps): React.JSX.Element {
  const visible = open ? doneItems : doneItems.slice(0, DONE_SHOWN);
  const since = `${clock(sinceMs)} 起`;
  return (
    <section className="home-since" data-home-block="since" aria-label="上次查看之后">
      {titled ? (
        <header className="home-sec__head">
          <h2 className="home-sec__title">上次查看之后</h2>
          <span className="home-sec__meta">{since}</span>
        </header>
      ) : (
        <p className="home-since__from">{since}</p>
      )}
      {doneItems.length > 0 ? (
        <ul className={`home-since__done-list${titled ? ' group' : ''}`}>
          {visible.map((d, i) => (
            <li key={`done-${i}`} className="home-item">
              <span className="home-item__title">
                <span className="home-mark home-mark--green">✓</span>
                <Text as="span">{d.text}</Text>
              </span>
              <Text as="span" className="home-item__sub">{d.projectName}</Text>
            </li>
          ))}
          {doneItems.length > DONE_SHOWN ? (
            <MoreToggle open={open} restText={`其余 ${doneItems.length - DONE_SHOWN} 项`} onToggle={onToggle} />
          ) : null}
        </ul>
      ) : (
        <p className="home-sec__empty">没有新的进展</p>
      )}
    </section>
  );
}

/**
 * 一行「转给领队」之后的样子（同工作台 AnomaliesSection #1858）：
 * - pending：撤回窗口还开着（5 秒内可撤回）；
 * - failed：没发出去，就地写原因，「转给领队」照旧能点。
 * 成功后这一行回到原样（不在表里）。
 */
export type HomeAskState = { phase: 'pending' } | { phase: 'failed'; reason: string };

/** 「转给领队」失败那一句（copy.md 1.12：动作失败写「X 失败：原因」） */
export function askFailedText(reason: string): string {
  return `发送失败：${reason}`;
}

export interface HomeAnomListProps {
  anomalies: HomeAnomalyItem[];
  leadAsk: Record<string, HomeAskState>;
  onAskLead: (key: string, pane: string, projectId: string, text: string) => void;
  onUndoAskLead: (key: string) => void;
  offline?: boolean;
}

/** 无人处理的异常：每处带「转给领队」，转出后 5 秒内可撤回；没发出去时就地写原因、可再点 */
export function HomeAnomList({
  anomalies,
  leadAsk,
  onAskLead,
  onUndoAskLead,
  offline = false,
}: HomeAnomListProps): React.JSX.Element {
  return (
    <section className="home-anoms" id="home-anoms" tabIndex={-1} data-home-block="anoms" aria-label="异常">
      <ul className="home-anoms__list">
        {anomalies.map((anom) => {
          const ask = leadAsk[anom.key];
          const askBtn = (
            <button
              type="button"
              className="home-link-btn"
              disabled={offline || anom.isBlocked}
              onClick={() => onAskLead(anom.key, anom.pane, anom.projectId, anom.text)}
            >
              转给领队
            </button>
          );
          return (
            <li key={anom.key} className="home-item">
              <Text as="span" className="home-item__title">{anom.text}</Text>
              <div className="home-item__row">
                <Text as="span" className="home-item__sub">{anom.projectName}</Text>
                <span className={`home-mark ${offline ? 'home-mark--gray' : 'home-mark--amber'}`}>
                  ▲ 无人处理
                </span>
                {ask?.phase === 'pending' ? (
                  <span className="home-ask-pending">
                    <span>已告诉领队（5 秒内可撤回）</span>
                    <button type="button" className="home-link-btn" onClick={() => onUndoAskLead(anom.key)}>
                      撤回
                    </button>
                  </span>
                ) : ask?.phase === 'failed' ? (
                  <span className="home-ask-pending">
                    <span role="status">{askFailedText(ask.reason)}</span>
                    {askBtn}
                  </span>
                ) : (
                  askBtn
                )}
              </div>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

/** 领队新回复露几条，其余收进「其余 N 条 ▸」 */
const REPLY_SHOWN = 2;

/** 领队新回复（◆ 待查看）：每条点了进这位领队的对话 */
export function HomeReplyList({
  replies,
  open = false,
  onToggle = () => {},
}: {
  replies: HomeLeadReplyItem[];
  open?: boolean;
  onToggle?: () => void;
}): React.JSX.Element {
  const leadHref = useLeadHref();
  const visible = open ? replies : replies.slice(0, REPLY_SHOWN);
  return (
    <section className="home-replies" data-home-block="replies" aria-label="领队回复">
      <ul className="home-since__reply-list">
        {visible.map((r) => (
          <li key={r.key} className="home-item">
            <a className="home-item__link" href={leadHref(r.projectId)}>
              <span className="home-item__head">
                <Text as="span">{r.projectName}</Text>
                <span className="home-tag home-tag--blue">◆ 待查看</span>
                {r.at ? <span>{clock(r.at)}</span> : null}
              </span>
              {r.text ? <Text as="span" className="home-item__text">{r.text}</Text> : null}
            </a>
          </li>
        ))}
        {replies.length > REPLY_SHOWN ? (
          <MoreToggle open={open} restText={`其余 ${replies.length - REPLY_SHOWN} 条`} onToggle={onToggle} />
        ) : null}
      </ul>
    </section>
  );
}

export interface HomeDoingListProps {
  doingItems: HomeDoingItem[];
  open: boolean;
  onToggle: () => void;
  isTall?: boolean;
}

/** 进行中：露 4 项（高屏 10 项），其余收进「其余 N 项 ▸」 */
export function HomeDoingList({
  doingItems,
  open,
  onToggle,
  isTall = false,
}: HomeDoingListProps): React.JSX.Element | null {
  const leadHref = useLeadHref();
  const limit = isTall ? 10 : 4;
  if (doingItems.length === 0) return null;
  const visible = open ? doingItems : doingItems.slice(0, limit);
  return (
    <section className="home-doing" data-home-block="doing" aria-label="进行中">
      <ul className="home-doing__list">
        {visible.map((it) => (
          <li key={it.key} className="home-item">
            <a className="home-item__link" href={leadHref(it.projectId)}>
              <Text as="span" className="home-item__title">{it.title}</Text>
              <span className="home-item__sub">
                <Text as="span">✻ {it.doersText}</Text>
                <Text as="span"> · {it.projectName}</Text>
              </span>
            </a>
          </li>
        ))}
        {doingItems.length > limit ? (
          <MoreToggle open={open} restText={`其余 ${doingItems.length - limit} 项`} onToggle={onToggle} />
        ) : null}
      </ul>
    </section>
  );
}
