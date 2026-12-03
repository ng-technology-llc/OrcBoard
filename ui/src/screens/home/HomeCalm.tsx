/**
 * 首页平静状态（Area A 无待办）
 *
 * 规范：docs/design/home.md 第 2 节（没有待办）；docs/design/rules.md「红 → 蓝 → 黑」。
 * - 没有无人处理的异常：提示「没有待你处理的事项」，大字写全看板进行中的工单合计「N 项进行中（…）」（没有时写「没有进行中的工单」）
 * - 没有待办、有无人处理的异常（#1537 W10）：第一焦点是「无人处理的异常 N 处」（display 大字、中性左线、
 *   每处带「转给领队」），进行中的工单那一句降到 title 字号；右栏不再重复列出这些异常（HomeScreen 传 anomsInMain）
 * - 没有待办、没有无人处理的异常、有领队新回复（◆ 待查看）（#1649）：第一焦点是「领队回复 N 条」（display 大字），
 *   每条点了进聊天页，进行中的工单那一句降到 title 字号；右栏「新动态」不再重复列出这些回复（HomeScreen 传 repliesInMain）
 * - 有人工作中时展示「分属 M 位领队，以下为各自正在进行的工作」，按领队分组列出工作中的工人
 * 不变式：除 as const 外禁止一切类型断言。
 */

import React, { useEffect, useRef, useState } from 'react';
import type { HomeBoardInput } from './home-types';
import { Progress, doingSummary, isWorking, waitsBackground } from '../../model/progress';
import {
  formatDuration,
  homeBare,
  getProjectName,
  extractProjects,
  getHomeAnomalies,
  getHomeLeadReplies,
} from './home-utils';
import { clock } from '../../model/time';
import { useWidth } from '../../ui/useWidth';
import { setDraft } from '../../api/drafts';
import { postJSON } from '../../api/client';
import { errorText } from '../../cards/ask/ask-util';
import { askFailedText } from './HomeProgress';
import type { HomeAskState } from './HomeProgress';
import { Text } from '../../parts/Text';
import { atLeastSpan, exactOf } from '../../parts/worker-row/format';

/** 「转给领队」后的撤回窗口，与右栏同一个时长 */
const ASK_LEAD_DELAY_MS = 5000;

export interface HomeCalmProps {
  board: HomeBoardInput | null | undefined;
  workingCount?: number;
  offline?: boolean;
}

export function HomeCalm({ board, offline = false }: HomeCalmProps): React.JSX.Element {
  const projects = extractProjects(board);
  const anomalies = getHomeAnomalies(board);
  const anomsFirst = anomalies.length > 0;
  // 红 → 蓝 → 黑：没有异常时，第二级里的「待查看」（领队新回复）接着当第一焦点
  const replies = getHomeLeadReplies(board);
  const repliesFirst = !anomsFirst && replies.length > 0;
  // 窄屏（<1024）的领队链接直接进手机整页 #leads/<项目>（#1622）
  const { isNarrow } = useWidth();
  const secondFirst = anomsFirst || repliesFirst;

  // 「转给领队」：key -> 在 5 秒撤回窗口里，或没发出去（带原因）；发出去了就不在表里
  const [askState, setAskState] = useState<Record<string, HomeAskState>>({});
  const askTimers = useRef<Record<string, ReturnType<typeof setTimeout>>>({});

  useEffect(() => {
    const timers = askTimers.current;
    return () => {
      for (const t of Object.values(timers)) clearTimeout(t);
    };
  }, []);

  const askLead = (key: string, pane: string, text: string) => {
    if (offline || askState[key]?.phase === 'pending') return;
    setDraft(pane, text);
    setAskState((prev) => ({ ...prev, [key]: { phase: 'pending' } }));
    askTimers.current[key] = setTimeout(async () => {
      delete askTimers.current[key];
      // 成功才收掉；失败时这一行留着写原因、可再点，与右栏「转给领队」一致（#2469）
      let failed: HomeAskState | null = null;
      try {
        await postJSON('/api/reply', { pane, text: `请处理：${text}` });
      } catch (err) {
        failed = { phase: 'failed', reason: errorText(err) };
      }
      setAskState((prev) => {
        // 发送途中已撤回的，不再改这一行
        if (prev[key]?.phase !== 'pending') return prev;
        const next = { ...prev };
        if (failed) next[key] = failed;
        else delete next[key];
        return next;
      });
    }, ASK_LEAD_DELAY_MS);
  };

  const undoAsk = (key: string) => {
    const t = askTimers.current[key];
    if (t) clearTimeout(t);
    delete askTimers.current[key];
    setAskState((prev) => {
      const next = { ...prev };
      delete next[key];
      return next;
    });
  };

  // 整理工作中工人按领队/项目分组
  const busyGroups = projects
    .map((p) => {
      const allWorkers = Progress.workers(p);
      const activeWorkers = allWorkers.filter(isWorking);
      return {
        project: p,
        projectName: getProjectName(p),
        workers: activeWorkers,
      };
    })
    .filter((g) => g.workers.length > 0);

  const workersLine = doingSummary(projects);

  return (
    <section className="home-calm" data-home-block="calm" aria-label="平静状态">
      {anomsFirst ? (
        <section
          className="home-calm-anoms"
          id="home-anoms"
          tabIndex={-1}
          data-home-block="anoms"
          aria-label="无人处理的异常"
        >
          <h2 className="home-calm-anoms__title">无人处理的异常 {anomalies.length} 处</h2>
          <ul className="home-calm-anoms__list">
            {anomalies.map((anom) => {
              const ask = askState[anom.key];
              const askBtn = (
                <button
                  type="button"
                  className="home-link-btn"
                  disabled={offline || anom.isBlocked}
                  onClick={() => askLead(anom.key, anom.pane, anom.text)}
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
                        <button
                          type="button"
                          className="home-link-btn"
                          onClick={() => undoAsk(anom.key)}
                        >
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
      ) : repliesFirst ? (
        <section className="home-calm-replies" data-home-block="replies" aria-label="领队回复">
          <h2 className="home-calm-anoms__title">领队回复 {replies.length} 条</h2>
          <ul className="home-calm-replies__list">
            {replies.map((r) => (
              <li key={r.key} className="home-item">
                <a
                  className="home-item__link"
                  href={isNarrow ? `#leads/${encodeURIComponent(r.projectId)}` : `#workbench?ws=${encodeURIComponent(r.projectId)}`}
                >
                  <span className="home-item__head">
                    <Text as="span">{r.projectName}</Text>
                    <span className="home-tag home-tag--blue">◆ 待查看</span>
                    {r.at ? <span>{clock(r.at)}</span> : null}
                  </span>
                  {r.text ? <Text as="span" className="home-item__text">{r.text}</Text> : null}
                </a>
              </li>
            ))}
          </ul>
        </section>
      ) : (
        <p className="home-calm-note" data-home-block="todo">
          没有待你处理的事项
        </p>
      )}

      <header className="home-calm-head" data-home-block="working">
        {secondFirst ? (
          <h2 className="home-calm-count">{workersLine}</h2>
        ) : (
          <h2 className="home-hero">{workersLine}</h2>
        )}
        {busyGroups.length > 0 ? (
          <p className="home-calm-sub">
            分属 {busyGroups.length} 位领队，以下为各自正在进行的工作
          </p>
        ) : null}
      </header>

      {busyGroups.length > 0 ? (
        <div className="home-calm-groups">
          {busyGroups.map((group) => (
            <section key={group.project.id} className="home-calm-group">
              <Text as="h2" className="home-calm-proj">{group.projectName}</Text>
              <ul className="home-calm-list">
                {group.workers.map((w) => {
                  const pane = w.pane || w.name;
                  const why = homeBare(w.activity?.what || w.activity?.said || w.brief || '');
                  const dur = atLeastSpan(w.for_seconds ?? 0, exactOf(w), formatDuration);
                  const waiting = waitsBackground(w);
                  const stepText = waiting ? '○ 等待后台任务' : why ? `✻ ${why}` : '';

                  return (
                    <li key={pane} className="home-calm-item">
                      <Text as="span" className="home-calm-item__who">{w.name}</Text>
                      <span className="home-calm-item__meta">
                        {dur ? ` · ${dur}` : ''}
                      </span>
                      <Text as="span" className="home-calm-item__step">
                        {stepText}
                      </Text>
                    </li>
                  );
                })}
              </ul>
            </section>
          ))}
        </div>
      ) : null}
    </section>
  );
}

export default HomeCalm;
