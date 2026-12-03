/**
 * 首页卡下那组可点的行（手机）和右列（宽屏）（#1650，样稿 A 第 3、9 张）
 *
 * - 窄于 1280：焦点卡下一组白底分组列表：
 *   「✓ 上次查看之后完成 N 项 ▸」「▲ 无人处理 · N 处异常 ▸」「◆ 领队回复 N 条 ▸」（有才出现）
 *   「✻ 进行中 · N 项 ▸」「✻ N 个工人工作中 ▸」「○ 待领队确认 N 项 ▸」「可直接清理 N 项 ›」（够条件才出现）。
 *   每行点了原位展开原来那一块的内容，焦点留在行上。
 * - ≥1280：右列（320–384）先露「上次查看之后」最近 3 项完成加「其余 N 项 ▸」，下面同样几行
 *   （完成的事已经露在上面，不再有那一行；工人那一行写「工人 · N 个工作中，共 M 个」）。不再分三栏、四栏。
 * - 「进行中」展开后末尾是「待开始」「未分配」「待领队确认」「有人处理的异常」各自折起的一行；
 *   工人展开后各去向折行照旧。
 * 记住上次查看时刻、转给领队 5 秒撤回、点工人看详情照旧。
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import React, { useState, useEffect, useRef } from 'react';
import type { HomeBoardInput, HomeQuestionItem } from './home-types';
import { setDraft } from '../../api/drafts';
import { postJSON } from '../../api/client';
import { errorText } from '../../cards/ask/ask-util';
import { useWidth } from '../../ui/useWidth';
import { AskCard } from '../../cards/ask/AskCard';
import {
  getHomeDoneItems,
  getHomeAnomalies,
  getHomeLeadReplies,
  getHomeDoingItems,
  getHomeNextItems,
  getHomeFoldsData,
  getHomeWorkersData,
} from './home-utils';
import { HomeDoneList, HomeAnomList, HomeReplyList, HomeDoingList } from './HomeProgress';
import type { HomeAskState } from './HomeProgress';
import { HomeNextSection, hasNextSection } from './HomeNextSection';
import { HomeWorkers } from './HomeWorkers';
import { HomeRow, HomeRows } from './HomeRows';
import { IdleResourcesBanner } from './IdleResourcesBanner';

/** 宽屏右列从这个宽度起（rules.md「断点」：≥1280 首页加右列） */
export const HOME_WIDE_MIN = 1280;

export interface HomeRightProps {
  board: HomeBoardInput | null | undefined;
  sinceMs: number;
  offline?: boolean;
  isTall?: boolean;
  /** 无人处理的异常已在主栏（HomeCalm）第一焦点列出时为真：不再有「无人处理」那一行（#1537） */
  anomsInMain?: boolean;
  /** 领队新回复已在主栏第一焦点列出时为真（#1649）：不再有「领队回复」那一行 */
  repliesInMain?: boolean;
  /** 已回答、待领队确认的题：「○ 待领队确认 N 项 ▸」展开后一张张列出 */
  answered?: HomeQuestionItem[];
}

export function HomeRight({
  board,
  sinceMs,
  offline = false,
  isTall = false,
  anomsInMain = false,
  repliesInMain = false,
  answered = [],
}: HomeRightProps): React.JSX.Element {
  const { width } = useWidth();
  const wide = width >= HOME_WIDE_MIN;
  // 展开状态：行（since / anoms / replies / doing / workers / confirmed）和行里各段共用一份，key 不重复
  const [expandedSections, setExpandedSections] = useState<Record<string, boolean>>({});
  // 转给领队的状态：anomKey -> 在 5 秒撤回窗口里，或没发出去（带原因）；发出去了就不在表里
  const [leadAsk, setLeadAsk] = useState<Record<string, HomeAskState>>({});
  const timerRefs = useRef<Record<string, ReturnType<typeof setTimeout>>>({});

  const toggleFold = (key: string) => {
    setExpandedSections((prev) => ({ ...prev, [key]: !prev[key] }));
  };
  const isOpen = (key: string): boolean => Boolean(expandedSections[key]);

  const doneItems = getHomeDoneItems(board, sinceMs);
  const anomalies = getHomeAnomalies(board);
  const replies = repliesInMain ? [] : getHomeLeadReplies(board);
  const doingItems = getHomeDoingItems(board);
  const nextItems = getHomeNextItems(board);
  const folds = getHomeFoldsData(board);
  const { working, byBucket, total: totalWorkers } = getHomeWorkersData(board);

  // 清理所有未完成的 timer
  useEffect(() => {
    const timers = timerRefs.current;
    return () => {
      for (const t of Object.values(timers)) clearTimeout(t);
    };
  }, []);

  const handleAskLead = (key: string, pane: string, _projectId: string, text: string) => {
    if (offline || leadAsk[key]?.phase === 'pending') return;

    setDraft(pane, text);
    setLeadAsk((prev) => ({ ...prev, [key]: { phase: 'pending' } }));

    const timer = setTimeout(async () => {
      delete timerRefs.current[key];
      // 成功才收掉；后台回错、超时、断网时这一行留着，写原因，「转给领队」能再点（#2469，同工作台 #1858）
      let failed: HomeAskState | null = null;
      try {
        await postJSON('/api/reply', { pane, text: `请处理：${text}` });
      } catch (err) {
        failed = { phase: 'failed', reason: errorText(err) };
      }
      setLeadAsk((prev) => {
        // 发送途中已撤回的，不再改这一行
        if (prev[key]?.phase !== 'pending') return prev;
        const next = { ...prev };
        if (failed) next[key] = failed;
        else delete next[key];
        return next;
      });
    }, 5000);

    timerRefs.current[key] = timer;
  };

  const handleUndoAskLead = (key: string) => {
    if (timerRefs.current[key]) {
      clearTimeout(timerRefs.current[key]);
      delete timerRefs.current[key];
    }
    setLeadAsk((prev) => {
      const next = { ...prev };
      delete next[key];
      return next;
    });
  };

  const showAnoms = anomalies.length > 0 && !anomsInMain;
  const showDoing = hasNextSection(nextItems.length, doingItems.length, folds);
  const workersLabel = wide
    ? `工人 · ${working.length} 个工作中，共 ${totalWorkers} 个`
    : `${working.length} 个工人工作中`;

  return (
    <div className="home-side" aria-label="右栏进展">
      {wide ? (
        <HomeDoneList
          sinceMs={sinceMs}
          doneItems={doneItems}
          open={isOpen('since-done')}
          onToggle={() => toggleFold('since-done')}
          titled
        />
      ) : null}

      <HomeRows>
        {!wide && doneItems.length > 0 ? (
          <HomeRow
            rowKey="since"
            open={isOpen('since')}
            onToggle={toggleFold}
            label={
              <span>
                <span className="home-mark home-mark--green">✓</span> 上次查看之后完成 {doneItems.length} 项
              </span>
            }
          >
            <HomeDoneList
              sinceMs={sinceMs}
              doneItems={doneItems}
              open={isOpen('since-done')}
              onToggle={() => toggleFold('since-done')}
            />
          </HomeRow>
        ) : null}

        {showAnoms ? (
          <HomeRow
            rowKey="anoms"
            open={isOpen('anoms')}
            onToggle={toggleFold}
            label={
              <span>
                <span className={`home-mark ${offline ? 'home-mark--gray' : 'home-mark--amber'}`}>▲ 无人处理</span>
                {' '}· {anomalies.length} 处异常
              </span>
            }
          >
            <HomeAnomList
              anomalies={anomalies}
              leadAsk={leadAsk}
              onAskLead={handleAskLead}
              onUndoAskLead={handleUndoAskLead}
              offline={offline}
            />
          </HomeRow>
        ) : null}

        {replies.length > 0 ? (
          <HomeRow
            rowKey="replies"
            open={isOpen('replies')}
            onToggle={toggleFold}
            label={
              <span>
                <span className="home-mark home-mark--blue">◆</span> 领队回复 {replies.length} 条
              </span>
            }
          >
            <HomeReplyList replies={replies} open={isOpen('since-replies')} onToggle={() => toggleFold('since-replies')} />
          </HomeRow>
        ) : null}

        {showDoing ? (
          <HomeRow
            rowKey="doing"
            open={isOpen('doing')}
            onToggle={toggleFold}
            label={
              <span>
                <span className="home-row__mark">✻</span> 进行中 · {doingItems.length} 项
              </span>
            }
          >
            <HomeDoingList
              doingItems={doingItems}
              open={isOpen('doing-all')}
              onToggle={() => toggleFold('doing-all')}
              isTall={isTall}
            />
            <HomeNextSection
              nextItems={nextItems}
              doingCount={doingItems.length}
              folds={folds}
              expandedSections={expandedSections}
              onToggleFold={toggleFold}
              isTall={isTall}
            />
          </HomeRow>
        ) : null}

        {/* 工人那一行一直在：没有工人时写「0 个工人工作中」，展开后写「没有工人」 */}
        {(
          <HomeRow
            rowKey="workers"
            open={isOpen('workers-row')}
            onToggle={() => toggleFold('workers-row')}
            label={
              wide ? (
                <span>{workersLabel}</span>
              ) : (
                <span>
                  <span className="home-row__mark">✻</span> {workersLabel}
                </span>
              )
            }
          >
            <HomeWorkers
              working={working}
              byBucket={byBucket}
              totalWorkers={totalWorkers}
              expandedSections={expandedSections}
              onToggleFold={toggleFold}
              isTall={isTall}
            />
          </HomeRow>
        )}

        {answered.length > 0 ? (
          <HomeRow
            rowKey="confirmed"
            open={isOpen('confirmed')}
            onToggle={toggleFold}
            extra={{ 'data-home-confirmed-sec': '1' }}
            label={
              <span>
                <span className="home-mark home-mark--gray">○</span> 待领队确认 {answered.length} 项
              </span>
            }
          >
            <div className="home-confirmed-cards">
              {answered.map((item) => (
                <div key={item.key} data-home-confirmed="1" className="home-confirmed-item">
                  <AskCard
                    ask={item.ask}
                    dialog={item.dialog}
                    pane={item.pane}
                    projectName={item.projectName}
                    offline={offline}
                  />
                </div>
              ))}
            </div>
          </HomeRow>
        ) : null}

        <IdleResourcesBanner board={board} />
      </HomeRows>
    </div>
  );
}

export default HomeRight;
