import { useEffect, useMemo, useRef, useState, type JSX } from 'react';
import { useBoard } from '../../api/board';
import { ApiError, postJSON } from '../../api/client';
import { useIssues } from '../../api/endpoints/issues';
import type { ApiRefresh } from '../../api/gen/actions/refresh';
import { writeLeadCompose } from '../../api/storage';
import { GroupedList, type ListGroup } from '../../parts/list';
import { useWidth } from '../../ui/breakpoints';
import { CircleButton } from '../../ui/CircleButton';
import { useRegisterLayer } from '../../ui/Layers';
import { PageHead } from '../../ui/PageHead';
import { Sheet } from '../../ui/Sheet';
import { TopBarFill } from '../../ui/TopBarSlots';
import { IssueDetail } from './IssueDetail';
import { IssueFilters } from './IssueFilters';
import { IssueRow } from './IssueRow';
import { issueDoersOf } from './issueDoers';
import { IssueSearch } from './IssueSearch';
import {
  DEFAULT_OPEN,
  EMPTY_FILTERS,
  GROUP_MARK,
  PROGRESS_ORDER,
  PROGRESS_WORD,
  askLeadDraft,
  filtersActive,
  filtersFromHash,
  hashFromFilters,
  leadAskFor,
  listIssues,
  viewIssues,
  type IssueFilters as Filters,
  type IssueRecord,
  type LeadAskTarget,
} from './model';
import './issues.css';

/** #2080：首轮采集未完成（/api/issues 回 503）时隔多久再问；和看板轮询同一个节奏 */
const NOT_COLLECTED_RETRY_MS = 2000;

function readHash(): string {
  return typeof window === 'undefined' ? '' : window.location.hash;
}

function sameFilters(a: Filters, b: Filters): boolean {
  return JSON.stringify(a) === JSON.stringify(b);
}

/** 「刷新」圆按钮的图标：22 的线条，转圈的箭头 */
function RefreshIcon(): JSX.Element {
  return (
    <svg width="22" height="22" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
      <path
        d="M20 12a8 8 0 1 1-2.34-5.66M20 4v4.5h-4.5"
        fill="none"
        stroke="currentColor"
        strokeWidth="2"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

/** 胶囊搜索框里的放大镜 */
function SearchIcon(): JSX.Element {
  return (
    <svg width="20" height="20" viewBox="0 0 24 24" aria-hidden="true" focusable="false">
      <circle cx="11" cy="11" r="6.5" fill="none" stroke="currentColor" strokeWidth="2" />
      <path d="M16 16l4.5 4.5" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" />
    </svg>
  );
}

function focusRowTitle(key: string): void {
  const el = document.querySelector<HTMLButtonElement>(`[data-key="${CSS.escape(key)}"] .issue-row__title`);
  el?.focus();
}

export function IssuesScreen(): JSX.Element {
  const [filters, setFiltersState] = useState<Filters>(() => filtersFromHash(readHash()));
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const [filtersOpen, setFiltersOpen] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [refreshError, setRefreshError] = useState<string | null>(null);
  const refreshingRef = useRef(false);
  const width = useWidth();
  const wide = width.width >= 1024;
  const dock = width.width >= 768;

  const issuesQuery = useIssues();
  const { data: boardData, isDisconnected } = useBoard();
  const issues = useMemo<IssueRecord[]>(() => issuesQuery.data?.issues ?? [], [issuesQuery.data]);
  // #2080：看板启动后首轮采集完成前，/api/issues 回 503 加说明。这是「还没读到」，不是读取失败，
  // 也不是「没有工单」：照读取中画，隔一会儿自己再问，采集完成后不用刷新就画出列表。
  const notCollected = issuesQuery.error instanceof ApiError && issuesQuery.error.status === 503;
  const reading = issuesQuery.isPending || notCollected;
  const { refetch: refetchIssues, errorUpdatedAt } = issuesQuery;
  useEffect(() => {
    if (!notCollected) return undefined;
    const timer = window.setTimeout(() => void refetchIssues(), NOT_COLLECTED_RETRY_MS);
    return () => window.clearTimeout(timer);
  }, [notCollected, errorUpdatedAt, refetchIssues]);
  const boardProjects = useMemo(
    () => (boardData?.board?.projects ?? []).map((p) => ({ id: p.id, label: p.label, name: p.name })),
    [boardData],
  );
  const leadProjects = useMemo(() => boardData?.board?.projects ?? [], [boardData]);

  // 地址变了（从别处点进来，比如工作台的工单链接）：按地址重设筛选。
  useEffect(() => {
    function onHashChange(): void {
      const fromHash = filtersFromHash(readHash());
      setFiltersState((prev) => (sameFilters(prev, fromHash) ? prev : fromHash));
    }
    window.addEventListener('hashchange', onHashChange);
    return () => window.removeEventListener('hashchange', onHashChange);
  }, []);

  // 筛选记在地址里：用户改筛选时写回地址（replaceState 不触发 hashchange，不会回头再读）。
  // 保留 state：里面有路由记的历史序号，擦掉了 Esc 会算错能不能后退（#2168）。
  function setFilters(next: Filters): void {
    setFiltersState(next);
    window.history.replaceState(window.history.state, '', hashFromFilters(next));
  }

  const base = useMemo(() => viewIssues(issues, filters.closed), [issues, filters.closed]);
  const list = useMemo(() => listIssues(issues, filters), [issues, filters]);
  const groups = useMemo<ListGroup<IssueRecord>[]>(
    () =>
      PROGRESS_ORDER.map((p) => ({
        id: p,
        title: PROGRESS_WORD[p],
        mark: GROUP_MARK[p],
        items: list.filter((i) => i.progress === p),
        defaultOpen: DEFAULT_OPEN[p] || filters.progress.includes(p),
        maxVisible: 30,
      }))
        // 没有项的组不画（#1543）：空着的「● 待你决定」也不留标题
        .filter((g) => g.items.length > 0),
    [list, filters.progress],
  );

  const selected = selectedKey ? (issues.find((i) => i.key === selectedKey) ?? null) : null;
  const active = filtersActive(filters);
  // 「筛选」按钮上写面板里选了几样（搜索词不在面板里，不算）
  const panelCount = filters.progress.length + filters.projects.length + filters.labels.length + (filters.closed ? 1 : 0);

  function leadAskOf(issue: IssueRecord): LeadAskTarget | null {
    return leadAskFor(issue, leadProjects);
  }

  function openIssue(issue: IssueRecord): void {
    setSelectedKey(issue.key);
  }

  function closeDetail(): void {
    const key = selectedKey;
    setSelectedKey(null);
    if (key) requestAnimationFrame(() => focusRowTitle(key));
  }

  // 详情是 Esc 的一层：Esc 关它，焦点回到打开它的那一行（由 Shell 的层栈统一处理）。
  useRegisterLayer({ id: 'issues-detail', isOpen: selected !== null, close: closeDetail });

  function askLead(issue: IssueRecord): void {
    const project = leadProjects.find((p) => p.id === issue.ws);
    const pane = project?.lead?.pane ?? '';
    if (pane) writeLeadCompose(pane, askLeadDraft(issue));
    window.location.hash = issue.ws ? `#leads/${encodeURIComponent(issue.ws)}` : '#leads';
  }

  function goAnswer(issue: IssueRecord, ask: LeadAskTarget): void {
    window.location.hash = `#inbox?ws=${encodeURIComponent(ask.ws)}&issue=${issue.number}`;
  }

  async function refresh(): Promise<void> {
    if (refreshingRef.current || isDisconnected) return;
    refreshingRef.current = true;
    setRefreshing(true);
    setRefreshError(null);
    try {
      const repos = [...new Set(issues.map((i) => i.repo).filter(Boolean))];
      if (repos.length > 0) {
        await postJSON<ApiRefresh>('/api/refresh', { repos });
      }
      await issuesQuery.refetch();
    } catch (err) {
      setRefreshError(err instanceof Error ? err.message : '刷新失败');
    } finally {
      refreshingRef.current = false;
      setRefreshing(false);
    }
  }

  // 读取中不写计数：还没读到时写「未关闭 0 项」就是把「还没读到」说成「没有」（#2080）
  const countText = reading
    ? ''
    : active
      ? `${list.length} 项 · 已筛选`
      : filters.closed
        ? `近 7 天关闭 ${base.length} 项`
        : `未关闭 ${base.length} 项`;

  const metaLine = (
    <p className="issues-meta">
      <span>{countText}</span>
      {active ? (
        <button type="button" className="issue-link" onClick={() => setFilters(EMPTY_FILTERS)}>
          清空筛选
        </button>
      ) : null}
    </p>
  );
  const refreshButton = (
    <CircleButton
      className="issues-refresh"
      aria-label={refreshing ? '刷新中…' : '刷新'}
      onClick={() => void refresh()}
      disabled={refreshing || isDisconnected}
    >
      <RefreshIcon />
    </CircleButton>
  );

  let body: JSX.Element;
  if (reading) {
    body = <p className="issues-note">正在读取各项目的 GitHub 工单…</p>;
  } else if (issuesQuery.isError) {
    body = <p className="issues-note">工单读取失败，请稍后再试。</p>;
  } else {
    body = (
      <GroupedList<IssueRecord>
        // 视图或进度筛选变了，分组要按新的默认展开重新算；不重挂的话收起状态会留在旧的分组上。
        key={`${filters.closed ? 'closed' : 'open'}|${filters.progress.join(',')}`}
        screenId="issues"
        groups={groups}
        joinFolded={!wide}
        empty={
          active ? (
            <div className="issues-empty">
              <p>没有符合筛选条件的工单</p>
              <button type="button" className="issue-link" onClick={() => setFilters(EMPTY_FILTERS)}>
                清空筛选
              </button>
            </div>
          ) : (
            <p className="issues-empty">没有符合筛选条件的工单</p>
          )
        }
        renderItem={(issue) => (
          <IssueRow
            issue={issue}
            doers={issueDoersOf(issue, leadProjects)}
            selected={issue.key === selectedKey}
            leadAsk={issue.progress === 'decide' ? leadAskOf(issue) : null}
            onOpen={openIssue}
            onAskLead={askLead}
            onGoAnswer={goAnswer}
          />
        )}
      />
    );
  }

  return (
    <section className="issues" data-screen="issues" data-wide={wide ? 'yes' : 'no'}>
      {wide ? (
        <PageHead className="issues-head" title="工单" sub={metaLine} end={refreshButton} />
      ) : (
        <TopBarFill center={null} end={refreshButton} />
      )}
      {refreshError ? (
        <p className="issues-note" role="alert">
          刷新失败：{refreshError}
        </p>
      ) : null}

      <div className="issues-tools">
        <IssueSearch q={filters.q} onChange={(q) => setFilters({ ...filters, q })} icon={<SearchIcon />} />
        {/* #1658：筛选收进面板（窄屏底部升起、宽屏右侧浮卡），按钮上写面板里选了几样 */}
        <button
          type="button"
          className="issues-filter-toggle"
          aria-expanded={filtersOpen}
          aria-haspopup="dialog"
          aria-label={panelCount ? `筛选，已选 ${panelCount} 项` : '筛选'}
          onClick={() => setFiltersOpen((v) => !v)}
        >
          <span>筛选</span>
          {panelCount ? <span className="issues-filter-count">{`${panelCount}`}</span> : null}
        </button>
      </div>

      <div className={`issues-grid${selected && dock ? ' has-dock' : ''}`}>
        <div className="issues-list" data-testid="issues-list">
          {!wide && !reading && !issuesQuery.isError && countText ? (
            <div className="issues-list-head">
              <h2 className="issues-list-head__title">{countText}</h2>
              {active ? (
                <button type="button" className="issue-link" onClick={() => setFilters(EMPTY_FILTERS)}>
                  清空筛选
                </button>
              ) : null}
            </div>
          ) : null}
          {body}
        </div>
        {selected && dock ? (
          <IssueDetail
            issue={selected}
            mode="dock"
            leadAsk={selected.progress === 'decide' ? leadAskOf(selected) : null}
            onClose={closeDetail}
            onAskLead={askLead}
            onGoAnswer={goAnswer}
          />
        ) : null}
        <Sheet open={filtersOpen} onOpenChange={setFiltersOpen} title="筛选" side className="issues-filter-sheet">
          <IssueFilters
            filters={filters}
            base={base}
            boardProjects={boardProjects}
            wide={wide}
            onChange={setFilters}
          />
        </Sheet>
      </div>
      {selected && !dock ? (
        <IssueDetail
          issue={selected}
          mode="sheet"
          leadAsk={selected.progress === 'decide' ? leadAskOf(selected) : null}
          onClose={closeDetail}
          onAskLead={askLead}
          onGoAnswer={goAnswer}
        />
      ) : null}
    </section>
  );
}

export default IssuesScreen;
