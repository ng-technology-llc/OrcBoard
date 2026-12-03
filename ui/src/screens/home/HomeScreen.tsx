/**
 * 首页画面总入口组件（HomeScreen）
 *
 * 规范：依据 docs/design/home.md 与 ux-design-v3.md 2.2 节。
 * - 结合 useWidth() 实现单栏与多栏响应式排布；
 * - 整合 Area A（HomeTodo 或 HomeCalm）和 HomeRight（卡下那组可点的行／宽屏右列，存储清理那一行也在里面）；
 * - 严守全站文字与颜色规范：全屏仅待办标签为红色，文本不含工单编号，字号>=15px；
 * - 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import React, { useState, useEffect, useMemo, useCallback, useRef } from 'react';
import { useBoard } from '../../api/board';
import { postJSON } from '../../api/client';
import { useCatchup } from '../../api/endpoints/catchup';
import { useWidth } from '../../ui/breakpoints';
import { PageHead } from '../../ui/PageHead';
import { countsOf } from '../../model/counts';
import { HomeTodo } from './HomeTodo';
import { HomeCalm } from './HomeCalm';
import { HomeCatchup, useCatchupShown } from './HomeCatchup';
import { HomeRight, HOME_WIDE_MIN } from './HomeRight';
import { PushBanner } from './PushBanner';
import {
  getSinceMs,
  resetSeenOnLeave,
  onVisibilityChange,
  startSeenBeat,
} from './home-seen';
import { homeBoardSinceSec, effectiveSinceMs } from './home-data';
import {
  getHomeQuestionItems,
  getHomeActionItems,
  getHomeAnsweredItems,
  getHomeAnomalies,
  getHomeLeadReplies,
} from './home-utils';
import './home.css';

function isRecord(val: unknown): val is Record<string, unknown> {
  return typeof val === 'object' && val !== null;
}

/** 看板返回的完成记录起点（done_since，UTC …Z）；取不到时为 null */
function doneSinceOf(board: unknown): string | null {
  if (isRecord(board) && typeof board.done_since === 'string') return board.done_since;
  if (isRecord(board) && isRecord(board.hb) && isRecord(board.hb.data)) {
    const ds = board.hb.data.done_since;
    if (typeof ds === 'string') return ds;
  }
  return null;
}

function msOf(iso: string | null): number | null {
  if (!iso) return null;
  const t = Date.parse(iso);
  return Number.isFinite(t) ? t : null;
}

export function HomeScreen(): React.JSX.Element {
  const { data: baseData, isDisconnected } = useBoard();
  const { width } = useWidth();
  const { data: catchupData } = useCatchup();
  const [readonlyShown, setReadonlyShown] = useState(false);
  const handleShownReadonly = useCallback(() => {
    setReadonlyShown(true);
  }, []);
  const mainRef = useRef<HTMLElement | null>(null);
  const waitKeys = useMemo(
    () => (catchupData?.items ?? []).filter((item) => item.section === 'wait').map((item) => item.key),
    [catchupData],
  );

  // 视口高度是否大于 1400px
  const [isTall, setIsTall] = useState<boolean>(() => {
    if (typeof window === 'undefined') return false;
    return window.innerHeight > 1400;
  });

  // 本次会话已处理的待操作卡 key 集合
  const [handledKeys, setHandledKeys] = useState<Set<string>>(() => new Set());

  // 记录上次查看时刻
  const [sinceMs, setSinceMs] = useState<number>(() => getSinceMs(doneSinceOf(baseData)));

  // 上次查看的时刻早于默认一天（看板默认只给最近一天的完成记录）时，带 since 再取一次（#1499）。
  // 不需要时 enabled 为 false，不另发请求。
  const longSince = homeBoardSinceSec(sinceMs, msOf(doneSinceOf(baseData)));
  const { data: longData } = useBoard({ since: longSince, enabled: longSince !== undefined });
  const boardData = longSince !== undefined && longData ? longData : baseData;
  // 第一次看板还没回来（一直没有数据）：画面只写「正在获取看板数据」（#1529）
  const loading = boardData === undefined;
  // 标题与列表都从实际覆盖的起点算：超过 7 天的按看板返回的 done_since 钳
  const shownSinceMs = effectiveSinceMs(sinceMs, msOf(doneSinceOf(boardData)));

  // 监听高度变化
  useEffect(() => {
    if (typeof window === 'undefined') return;
    const handleResize = () => {
      setIsTall(window.innerHeight > 1400);
    };
    window.addEventListener('resize', handleResize);
    return () => window.removeEventListener('resize', handleResize);
  }, []);

  // 页面在前台时每 30 秒记一次此刻（#1499）；卸载时清掉定时器
  useEffect(() => startSeenBeat(), []);

  // 监听页面可见性与离开
  useEffect(() => {
    if (typeof document === 'undefined') return;
    const handleVisChange = () => {
      const reset = onVisibilityChange(document.visibilityState === 'hidden');
      if (reset) {
        setSinceMs(getSinceMs());
      }
    };
    document.addEventListener('visibilitychange', handleVisChange);
    return () => {
      document.removeEventListener('visibilitychange', handleVisChange);
      resetSeenOnLeave();
    };
  }, []);

  // 提取提问、待操作、已回答
  const questions = useMemo(() => getHomeQuestionItems(boardData), [boardData]);
  const actions = useMemo(() => getHomeActionItems(boardData, handledKeys), [boardData, handledKeys]);
  const answered = useMemo(() => getHomeAnsweredItems(boardData), [boardData]);

  // 从 model/counts.ts 提取统计数（严守单一数据源）
  const counts = useMemo(() => countsOf(boardData), [boardData]);
  const workingWorkersCount = counts.workingWorkers;

  // 已回答、待领队确认的题收进卡下那组行（「○ 待领队确认 N 项 ▸」，#1650），不再占主栏
  const hasTodo = questions.length > 0 || actions.length > 0;

  // 没有待办、有无人处理的异常：第一焦点在主栏（HomeCalm），右栏的「异常」区不再重复列出（#1537 W10）
  const anomalies = useMemo(() => getHomeAnomalies(boardData), [boardData]);
  const anomsInMain = !loading && !hasTodo && anomalies.length > 0;
  // 没有待办、没有无人处理的异常、有领队新回复：「待查看」是第一焦点，在主栏列出，右栏「新动态」不再重复（#1649）
  const replies = useMemo(() => getHomeLeadReplies(boardData), [boardData]);
  const repliesInMain = !loading && !hasTodo && anomalies.length === 0 && replies.length > 0;

  // 处理待操作的「已处理」POST /api/reply
  const handleMarkActionHandled = useCallback(
    async (key: string, pane: string, title: string): Promise<boolean> => {
      if (!pane || !title) return false;
      // 走 postJSON：后台回错、断网、超时都返回 false，调用方（HomeTodo）写「发送失败」、不标已处理（#2469）
      try {
        await postJSON('/api/reply', { pane, text: `已处理：${title}` });
      } catch {
        return false;
      }
      setHandledKeys((prev) => {
        const next = new Set(prev);
        next.add(key);
        return next;
      });
      return true;
    },
    [],
  );

  useCatchupShown({
    targetRoot: mainRef,
    targetSelector: 'section.home-todo',
    keys: waitKeys,
    enabled: !loading && !isDisconnected && hasTodo && waitKeys.length > 0,
    readonlyBlocked: readonlyShown,
    onReadonly: handleShownReadonly,
  });

  // 分栏（#1650）：窄于 1280 一栏，卡下是那组可点的行；≥1280 主列（最宽 720）加右列（320–384），不再分三栏、四栏
  const layoutClass = width >= HOME_WIDE_MIN ? 'home-layout--two' : 'home-layout--single';

  return (
    <div
      className={`home-page ${layoutClass}`}
      data-testid="home-page"
      data-disconnected={isDisconnected ? 'true' : 'false'}
    >
      <div className="home-container">
        {/* 主栏（Area A） */}
        <main ref={mainRef} className="home-main" aria-label="待办与工作状态">
          {/* 宽屏页头（#1951）：页名「首页」，每个分支（读取中、待办、平静……）都画；窄屏部件不画，页名在顶栏 */}
          <PageHead title="首页" className="home-page-head" />
          {/* 开启本设备通知那一行（#2556）：页头之后、待办之前；能开还没开、或 iPhone 没从主屏打开时才画 */}
          <PushBanner offline={isDisconnected} />
          {loading ? (
            // 第一次看板还没回来：不画空状态（「没有待你处理的事项」「0 个工人工作中」），只写一行（#1529）
            <p className="home-loading" data-home-block="loading" role="status">
              正在获取看板数据
            </p>
          ) : hasTodo ? (
            <HomeTodo
              questions={questions}
              actions={actions}
              onMarkActionHandled={handleMarkActionHandled}
              offline={isDisconnected}
            />
          ) : (
            <HomeCalm board={boardData} workingCount={workingWorkersCount} offline={isDisconnected} />
          )}
          {!loading ? (
            <HomeCatchup
              board={boardData}
              catchup={catchupData}
              offline={isDisconnected}
              readonlyBlocked={readonlyShown}
              onReadonly={handleShownReadonly}
            />
          ) : null}
        </main>

        {/* 卡下那组行（手机）／右列（宽屏）；看板还没到时不画，免得写出「没有新的进展」之类的空状态（#1529） */}
        <aside className="home-aside" aria-label="全局进展与工人">
          {loading ? null : (
            <HomeRight
              board={boardData}
              sinceMs={shownSinceMs}
              offline={isDisconnected}
              isTall={isTall}
              anomsInMain={anomsInMain}
              repliesInMain={repliesInMain}
              answered={answered}
            />
          )}
        </aside>
      </div>
    </div>
  );
}

export default HomeScreen;
