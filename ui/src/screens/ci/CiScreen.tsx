/**
 * CI 队列画面（登记见 index.ts）。
 * 依据：docs/design/ci-queue.md；
 * 新样子（#1659，方案 #1621 第 2 节「CI 队列」）：各区是白卡，一栏最宽 720，≥1280 两栏；空段不画。
 * 一栏（#2358、#2457）：合成三块「队列 N」「机器」「最近完成 N」，组标题 17 加粗在白块外上方；
 * 不再在组标题下另放零散灰字，「最长已等待」并进排队中一段，「跟踪的仓库」和更新时间是最后一块的最后几行，
 * 页面上没有不属于任何块的零散字。两栏照旧。
 * 数据：/api/ci 经 usePoll 读取；看板断线时横幅与外壳心跳同一句。
 * 不变式：没有类型断言（as const 除外）。画面不引用别的画面。
 */

import React, { useMemo } from 'react';
import { GroupedList } from '../../parts/list';
import type { ListGroup } from '../../parts/list';
import { useWidth } from '../../ui/breakpoints';
import { PageHead } from '../../ui/PageHead';
import { useBoard } from '../../api/board';
import { buildCiView, longestWaitOf, type CiView, type JobView } from './model';
import {
  Banners,
  FooterBlock,
  HeadTime,
  Header,
  JobGroup,
  JobItem,
  NarrowGroup,
  PoolBlock,
  headerSummaryOf,
} from './CiParts';
import { useCiPoll } from './usePoll';
import { hmsOf } from './format';
import './ci.css';

/** 每个分栏放哪些区：≥1280 两栏，右边只放最近完成和页底（不再分三栏四栏）；1 栏另排三块（NarrowLayout，#2358） */
type ColumnKey = 'head' | 'running' | 'queued' | 'pools' | 'recent';

/** 最多两栏：外壳的栏数（useWidth）在 1920、2880 起是 3、4，本页一律按 2 排 */
export function ciColumnsOf(count: number): number {
  return count >= 2 ? 2 : 1;
}

const TWO_COLUMNS: ColumnKey[][] = [['head', 'running', 'queued', 'pools'], ['recent']];

/** 有数据，且运行中、排队中、等运行器上线和各种等待都是空的：页头那一句「没有运行中或排队中的任务」已经说完，两区不再各写一遍 */
export function idleOf(view: CiView): boolean {
  return (
    view.hasData &&
    view.running.length === 0 &&
    view.queued.length === 0 &&
    view.noRunner.length === 0 &&
    view.pendingJobs.length === 0 &&
    view.waiting.length === 0 &&
    view.pendingRuns.length === 0 &&
    view.starting.length === 0
  );
}

interface RegionProps {
  view: CiView;
  offline: boolean;
  /** 一栏（#2358）：是「队列」那一块里的一段，不自己画白卡，段名 17 加粗（h3），不用 20 号区名 */
  segment?: boolean;
}

function RunningRegion({ view, offline, segment = false }: RegionProps): React.JSX.Element {
  const n = view.running.length;
  const Title = segment ? 'h3' : 'h2';
  return (
    <section
      className={segment ? 'ci-region ci-region--running ci-segment-block' : 'ci-region ci-region--running card'}
      aria-labelledby="ci-running-title"
    >
      <Title
        id="ci-running-title"
        className={segment ? 'ci-group-title' : 'ci-region-title ci-region-title--display'}
      >
        <span className="ci-mark" aria-hidden="true">✻ </span>
        运行中{view.hasData ? ` ${n} 项` : ''}
      </Title>
      {!view.hasData ? (
        <p className="ci-note">{view.noDataText}</p>
      ) : n === 0 ? (
        <p className="ci-note">没有运行中的任务</p>
      ) : (
        <div className="ci-items">
          {view.running.map((j) => (
            <JobItem key={j.key} job={j} offline={offline} />
          ))}
        </div>
      )}
    </section>
  );
}

function QueuedRegion({ view, offline, segment = false }: RegionProps): React.JSX.Element {
  const n = view.queued.length;
  const longest = segment ? longestWaitOf(view) : '';
  const Title = segment ? 'h3' : 'h2';
  return (
    <section
      className={segment ? 'ci-region ci-region--queued ci-segment-block' : 'ci-region card'}
      aria-labelledby="ci-queued-title"
    >
      <Title
        id="ci-queued-title"
        className={segment ? 'ci-group-title' : 'ci-region-title ci-region-title--display'}
      >
        <span className="ci-mark" aria-hidden="true">○ </span>
        排队中{view.hasData ? ` ${n} 项` : ''}
      </Title>
      {!view.hasData ? (
        <p className="ci-note">{view.noDataText}</p>
      ) : (
        <>
          {n === 0 ? (
            <p className="ci-note">没有排队中的任务</p>
          ) : (
            <>
              {longest ? <p className="ci-note">{longest}</p> : null}
              <p className="ci-note">按排队先后排列，实际启动次序由 GitHub 决定</p>
              <div className="ci-items">
                {view.queued.map((j) => (
                  <JobItem key={j.key} job={j} offline={offline} />
                ))}
              </div>
            </>
          )}
          <JobGroup
            title="等运行器上线"
            note="需要的运行器不在线，上线后才会启动，不占现有的运行器"
            items={view.noRunner}
            offline={offline}
            mark="▲"
            markTone="amber"
            count={view.noRunner.length}
            unit="项"
            segment={segment}
          />
          <JobGroup
            title="等待上一次同类运行结束"
            note="上一次结束后才开始，不算排队"
            items={view.pendingJobs}
            offline={offline}
            mark="○"
            count={view.pendingJobs.length}
            unit="项"
            segment={segment}
          />
          <JobGroup
            title="等待批准"
            note="等待有人批准，不占运行器"
            items={view.waiting}
            offline={offline}
            mark="○"
            count={view.waiting.length}
            unit="项"
            segment={segment}
          />
          <JobGroup
            title="等待上一次同类运行结束（未生成任务）"
            note="上一次结束后才生成任务，不占运行器"
            items={view.pendingRuns}
            offline={offline}
            mark="○"
            count={view.pendingRuns.length}
            unit="个运行"
            segment={segment}
          />
          <JobGroup
            title="即将开始"
            note="GitHub 正在生成任务"
            items={view.starting}
            offline={offline}
            mark="○"
            count={view.starting.length}
            unit="个运行"
            segment={segment}
          />
        </>
      )}
    </section>
  );
}

function PoolsRegion({ view }: { view: CiView }): React.JSX.Element {
  return (
    <div className="ci-pools" data-ci-pools="true">
      {view.pools.map((p) => (
        <PoolBlock key={p.key} pool={p} />
      ))}
    </div>
  );
}

function recentTotalOf(view: CiView): number {
  return view.recentFailed.length + view.recentEnded.length + view.recentPassed.length;
}

function useRecentGroups(view: CiView, offline: boolean): ListGroup<JobView>[] {
  return useMemo<ListGroup<JobView>[]>(
    () => ([
      {
        id: 'failed',
        title: '未通过',
        mark: '▲',
        items: view.recentFailed,
        defaultOpen: true,
        maxVisible: 5,
        renderItem: (job) => <JobItem job={job} offline={offline} />,
      },
      {
        id: 'ended',
        title: '已结束',
        mark: '–',
        items: view.recentEnded,
        defaultOpen: true,
        renderItem: (job) => <JobItem job={job} offline={offline} />,
      },
      {
        id: 'passed',
        title: '已通过',
        mark: '✓',
        items: view.recentPassed,
        defaultOpen: false,
        foldedSummary: (count: number) => `✓ 已通过 ${count} 项 ▸`,
        renderItem: (job) => <JobItem job={job} offline={offline} />,
      },
      // 没有项的段整段不画（#1542）：「未通过」「已结束」是展开着的段，空了会只剩一个段名
    ] satisfies ListGroup<JobView>[]).filter((g) => g.items.length > 0),
    [view.recentFailed, view.recentEnded, view.recentPassed, offline],
  );
}

function RecentRegion({ view, offline }: { view: CiView; offline: boolean }): React.JSX.Element {
  const total = recentTotalOf(view);
  const groups = useRecentGroups(view, offline);
  return (
    <section className="ci-region card" aria-labelledby="ci-recent-title">
      <GroupedList<JobView>
        screenId="ci"
        sectionTitle={
          <span id="ci-recent-title">
            最近完成{view.hasData ? ` ${total} 项` : ''}
          </span>
        }
        groups={groups}
        empty={view.hasData ? '还没有已结束的任务' : view.noDataText}
      />
    </section>
  );
}

/** 一栏：「队列 N」（运行中 + 排队中）、「机器」、「最近完成 N」三块 */
function NarrowLayout({
  view,
  offline,
  idle,
}: {
  view: CiView;
  offline: boolean;
  idle: boolean;
}): React.JSX.Element {
  const groups = useRecentGroups(view, offline);
  const queueTitle = `队列${view.hasData ? ` ${view.running.length + view.queued.length}` : ''}`;
  const recentTitle = `最近完成${view.hasData ? ` ${recentTotalOf(view)} 项` : ''}`;
  return (
    <>
      <NarrowGroup
        id="ci-queue-title"
        title={queueTitle}
        className="ci-group--queue"
        head={
          <>
            <header className="ci-head ci-group-head-wrap" data-ci-head="true">
              <h2 id="ci-queue-title" className="group-title ci-group-head">
                {queueTitle}
              </h2>
            </header>
            <Banners banners={view.banners} />
          </>
        }
      >
        {idle ? (
          <p className="ci-note ci-idle-note">没有运行中或排队中的任务</p>
        ) : (
          <>
            <RunningRegion view={view} offline={offline} segment />
            <QueuedRegion view={view} offline={offline} segment />
          </>
        )}
      </NarrowGroup>
      <NarrowGroup id="ci-pools-title" title="机器" className="ci-group--pools" blockProps={{ 'data-ci-pools': 'true' }}>
        {view.pools.map((p) => (
          <PoolBlock key={p.key} pool={p} segment />
        ))}
      </NarrowGroup>
      <NarrowGroup id="ci-recent-title" title={recentTitle} className="ci-group--recent">
        <GroupedList<JobView>
          screenId="ci"
          groups={groups}
          empty={view.hasData ? '还没有已结束的任务' : view.noDataText}
        />
        <FooterBlock view={view} inBlock />
        <HeadTime view={view} />
      </NarrowGroup>
    </>
  );
}

export function CiScreen(): React.JSX.Element {
  const { columns } = useWidth();
  const board = useBoard();
  const poll = useCiPoll(true);
  const isDisconnected = board.isDisconnected;
  const offline = isDisconnected;

  const nowSec = poll.nowMs / 1000;
  const ci = poll.data;
  const lastOkMs = poll.dataUpdatedAt || poll.nowMs;
  const disconnectedText = isDisconnected
    ? `无法连接看板服务 · 以下为 ${hmsOf(lastOkMs / 1000)} 的旧数据`
    : null;

  // 每秒重算一次（nowMs 每秒变化）：视图很小，只是几处文字在走
  let view: CiView | null = null;
  if (ci) {
    const scanElapsed = poll.dataUpdatedAt
      ? Math.max(0, Math.floor((poll.nowMs - poll.dataUpdatedAt) / 1000))
      : 0;
    const scanSec =
      ci.scanning_seconds !== null && ci.scanning_seconds !== undefined
        ? ci.scanning_seconds + scanElapsed
        : null;
    view = buildCiView(ci, nowSec, {
      fetchError: poll.error ? poll.error.message : null,
      disconnectedText,
      lastDataSec: poll.dataUpdatedAt ? lastOkMs / 1000 : null,
      scanSec,
      firstPassSec: scanSec,
    });
  }

  if (!view) {
    return (
      <div className="ci-page" data-ci-loading="true" data-cols={ciColumnsOf(columns)}>
        <PageHead title="CI 队列" className="ci-page-head" />
        {poll.error ? (
          <Banners banners={[{ key: 'fetch', text: `无法读取 CI 队列（${poll.error.message}）` }]} />
        ) : null}
        <p className="ci-note">暂无数据</p>
      </div>
    );
  }

  const colCount = ciColumnsOf(columns);
  const idle = idleOf(view);

  if (colCount === 1) {
    return (
      <div className="ci-page" data-ci-page="true" data-cols={colCount} data-offline={offline || undefined}>
        <div className="ci-cols">
          <div className="ci-col" data-col={0}>
            <PageHead title="CI 队列" className="ci-page-head" />
            <NarrowLayout view={view} offline={offline} idle={idle} />
          </div>
        </div>
      </div>
    );
  }
  const byKey: Record<ColumnKey, React.JSX.Element | null> = {
    head: (
      <>
        <Header view={view} summaryLine={headerSummaryOf(view)} />
        <Banners banners={view.banners} />
      </>
    ),
    running: idle ? null : <RunningRegion view={view} offline={offline} />,
    queued: idle ? null : <QueuedRegion view={view} offline={offline} />,
    pools: <PoolsRegion view={view} />,
    recent: (
      <>
        <RecentRegion view={view} offline={offline} />
        <FooterBlock view={view} />
      </>
    ),
  };

  return (
    <div className="ci-page" data-ci-page="true" data-cols={colCount} data-offline={offline || undefined}>
      <div className="ci-cols">
        {TWO_COLUMNS.map((keys, i) => (
          <div className="ci-col" key={keys.join('-')} data-col={i}>
            {i === 0 ? <PageHead title="CI 队列" className="ci-page-head" /> : null}
            {keys.map((k) => (
              <React.Fragment key={k}>{byKey[k]}</React.Fragment>
            ))}
          </div>
        ))}
      </div>
    </div>
  );
}

export default CiScreen;
