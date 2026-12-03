import React, { Suspense, lazy, useCallback, useRef, useState } from 'react';
import { useBoard } from '../../../../api/board';
import type { Agent, Project } from '../../../../api/types';
import { computeProjectCounts, countedWorkersOf, getProjectWorkers } from '../../../../model/counts';
import { PLACES, whereabouts, type WorkerBucket } from '../../../../model/progress';
import { WorkerRows } from '../../../../parts/worker-row';
import type { WorkerRowAgent } from '../../../../parts/worker-row/types';
import { useRegisterLayer } from '../../../../ui/Layers';
import './workers.css';

// 「关闭这 N 个窗口」只在折开「已完成，待关闭」后才出现，挪出首屏按需加载（#1244）
const CloseWindows = lazy(() => import('./CloseWindows'));

/** 工作中逐个列的上限：默认 8 个，高屏（高度不小于 1400）16 个（设计 2.1「工人栏」）。 */
export const WORKING_LIMIT = 8;
export const WORKING_LIMIT_TALL = 16;

/** 存储清理的路由（#898 登记）。 */
export const RESOURCES_HASH = '#resources';

export interface WorkersBlockProps {
  ws: string;
  /**
   * 这一块是「完整简报」里的那一份（<1280）：从这里点工人，详情原地换掉完整简报，左上角「‹ 返回」（3.7）。
   * 地址上多带一个 from=full，详情侧栏据此显示返回、并按返回方向还原。
   */
  fromFull?: boolean;
  /**
   * 挂在进度块末尾的那一份（宽屏与完整简报，#1438）：不列标题；合计照列，工作中只列没有在进度的行里列过的工人。
   */
  rest?: boolean;
  /** rest 时：已经在进度的行里列过的工人名，这里不再列 */
  listed?: ReadonlySet<string>;
  /** 末尾去存储清理那个按钮的字；「工人和需求」面板写「存储清理」（#1642，同 #1545），不给照旧 */
  resourcesLabel?: string;
}

/**
 * 去向的记号（口径见 docs/design/status-legend.md）：已完成写 ✓，空闲写 –，状态未知写 ▲（琥珀：出了问题、没人在管），
 * 其余在等的写 ○（灰）。等待领队处理属于 ○「在等，不用你管」，所以不再用 ▲（#1494：▲ 只表示一种意思）。
 */
export function markOf(bucket: WorkerBucket): string {
  if (bucket === '已完成，待关闭') return '✓';
  if (bucket === '空闲') return '–';
  if (bucket === '状态未知') return '▲';
  return '○';
}

/** 折起的一组里要注意的那一档（只有状态未知：琥珀）；其余组的字是正文色，不带档色。 */
export function toneOfBucket(bucket: WorkerBucket): 'amber' | null {
  return bucket === '状态未知' ? 'amber' : null;
}

/** 当前项目：与现状栏一样，按 ws 找（id 或名字），找不到取第一个项目。 */
export function projectOf<T extends { id: string; name: string }>(projects: readonly T[] | undefined, ws: string): T | undefined {
  if (!projects || projects.length === 0) return undefined;
  return projects.find((p) => p.id === ws || p.name === ws) ?? projects[0];
}

/**
 * 地址里加上 detail=<值>（#900 的约定：detail=worker:<窗格> 或 detail=task:<编号>）。
 * 原有的 ws 等参数保留；已有的 detail 换掉。不对值做编码，保持 worker:w1:x1 的写法。
 */
export function detailHash(hash: string, value: string, fromFull = false): string {
  const raw = hash.replace(/^#/, '');
  const [path = '', query = ''] = raw.split('?');
  const kept = query
    .split('&')
    .filter((kv) => kv !== '' && !kv.startsWith('detail=') && !kv.startsWith('from='));
  const tail = fromFull ? [...kept, `detail=${value}`, 'from=full'] : [...kept, `detail=${value}`];
  return `#${path}?${tail.join('&')}`;
}

/** 工人一行部件要的角色：只保留它认识的 kind，没有就没有。 */
function roleOf(a: Agent): WorkerRowAgent['role'] {
  if (!a.role || !a.role.kind) return null;
  return { kind: a.role.kind, word: a.role.word ?? null };
}

/** 看板的工人交给工人一行部件：null 的状态换成没有，角色按部件的口径收窄，其余字段照原样。 */
export function toRowAgent(a: Agent): WorkerRowAgent {
  return { ...a, status: a.status ?? undefined, role: roleOf(a) };
}

function tallScreen(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false;
  return window.matchMedia('(min-height: 1400px)').matches;
}

/**
 * 本项目的工人按去向归位（每人一个桶，桶的先后按 PLACES）；
 * 去向的判定只在 model/progress 的 whereabouts，工人的范围与 model/counts 一致。
 */
export function placeWorkers(project: Project): Map<WorkerBucket, Agent[]> {
  const byBucket = new Map<WorkerBucket, Agent[]>();
  // 工人范围与数（「共 M 个」「N 个工作中」）同一份：countedWorkersOf（#1492）
  const placed = countedWorkersOf(project).map((a) => ({ a, bucket: whereabouts(project, a).bucket }));
  for (const bucket of PLACES) {
    const rows = placed
      .filter((x) => x.bucket === bucket)
      .sort((x, y) => (x.a.for_seconds ?? 0) - (y.a.for_seconds ?? 0));
    if (rows.length > 0) byBucket.set(bucket, rows.map((x) => x.a));
  }
  return byBucket;
}

/**
 * 工人行的点击入口（行内没有按钮的地方）：点工单号写 detail=task:<编号>，点行内其他空白写 detail=worker:<窗格>。
 * 按钮、终端块不算入口。断线时不响应。
 */
export function openFromRow(e: React.MouseEvent, agents: readonly Agent[], fromFull: boolean): void {
  if (!(e.target instanceof Element)) return;
  if (e.target.closest('button, a, .wr-term')) return;
  const row = e.target.closest('li.wr');
  if (!row) return;
  const where = e.target.closest('.wr-where');
  if (where) {
    const m = /^#(\d+)/.exec(where.textContent ?? '');
    if (m?.[1]) window.location.hash = detailHash(window.location.hash, `task:${m[1]}`, fromFull);
    return;
  }
  const name = (row.querySelector('.wr-name')?.textContent ?? '').trim();
  const agent = agents.find((a) => a.name === name);
  if (agent?.pane) window.location.hash = detailHash(window.location.hash, `worker:${agent.pane}`, fromFull);
}

/**
 * 工作台「工人」块：这位领队手下的工人。
 * 工作中的逐个列（用工人一行部件，可打开终端）；其余按去向各折成一行「○ 等待评审 2 个 ▸」，展开才列名字。
 * 数字只经 model/counts 取，去向只经 model/progress 判定，本块不自己算。断线时本块的动作全部停用。
 */
export default function WorkersBlock({
  ws,
  fromFull = false,
  rest = false,
  listed,
  resourcesLabel = '去存储清理',
}: WorkersBlockProps): React.JSX.Element | null {
  const { data: board, isDisconnected } = useBoard();
  const project = projectOf(board?.board?.projects, ws);
  const [showAllWorking, setShowAllWorking] = useState<boolean>(false);
  const [openGroups, setOpenGroups] = useState<ReadonlySet<WorkerBucket>>(() => new Set());
  /** 折组的按钮：收起后把焦点还回那一行 */
  const groupBtns = useRef<Map<WorkerBucket, HTMLButtonElement | null>>(new Map());

  /** Esc 只收起折开的去向组，焦点回到折组的那一行；再按 Esc 才是弹层、后退 */
  const closeGroups = useCallback((): void => {
    const first = [...openGroups][0];
    setOpenGroups(new Set());
    if (first) groupBtns.current.get(first)?.focus();
  }, [openGroups]);

  useRegisterLayer({ id: 'wk-worker-fold', isOpen: openGroups.size > 0, close: closeGroups });

  if (!project) {
    if (rest) return null;
    return (
      <section className="wk-block" data-testid="workers-block" aria-label="工人">
        <h2 className="wk-title">工人</h2>
      </section>
    );
  }

  const counts = computeProjectCounts(project);
  const byBucket = placeWorkers(project);
  // 远程访问（不在本机）时关窗这类动作停用：后台只让本机做
  const remote = board?.access?.remote === true;
  const working = (byBucket.get('工作中') ?? []).filter((a) => !listed?.has(a.name));
  const limit = tallScreen() ? WORKING_LIMIT_TALL : WORKING_LIMIT;
  const shown = showAllWorking ? working : working.slice(0, limit);
  const more = working.length - shown.length;
  const folded = PLACES.filter((b) => b !== '工作中' && byBucket.has(b)).map((bucket) => ({
    bucket,
    agents: byBucket.get(bucket) ?? [],
  }));
  const allAgents = getProjectWorkers(project);

  const toggleGroup = (bucket: WorkerBucket): void => {
    setOpenGroups((prev) => {
      const next = new Set(prev);
      if (next.has(bucket)) next.delete(bucket);
      else next.add(bucket);
      return next;
    });
  };

  return (
    <section className="wk-block" data-testid="workers-block" aria-label="工人">
      {rest ? null : <h2 className="wk-title">工人</h2>}
      <p className="wk-sum" data-testid="workers-sum">
        {counts.totalWorkers === 0
          ? '现在没有工人'
          : `工人 ${counts.workingWorkers} 个工作中，共 ${counts.totalWorkers} 个`}
      </p>

      <div
        className="wk-rows"
        onClick={(e) => {
          if (!isDisconnected) openFromRow(e, allAgents, fromFull);
        }}
      >
        {shown.length > 0 ? <WorkerRows agents={shown.map(toRowAgent)} /> : null}
      </div>
      {more > 0 || (showAllWorking && working.length > limit) ? (
        <button
          type="button"
          className="wk-more"
          aria-expanded={showAllWorking}
          onClick={() => setShowAllWorking((v) => !v)}
        >
          <span className="fold-label">{showAllWorking ? '收起' : `其余 ${more} 个`}</span>{' '}
          <span className="fold-arrow">{showAllWorking ? '▾' : '▸'}</span>
        </button>
      ) : null}

      {folded.map(({ bucket, agents }) => {
        const open = openGroups.has(bucket);
        // 远程 agent 不算（#2616）：关窗走本机存储清理接口，远程窗格不在它的清单里；看板也不替 Owner 关远程机器上的窗口
        const closable = bucket === '已完成，待关闭' ? agents.filter((a) => !a.remote) : [];
        return (
          <div className="wk-group" key={bucket} data-group={bucket}>
            <button
              type="button"
              className="wk-group-btn"
              aria-expanded={open}
              ref={(el) => {
                groupBtns.current.set(bucket, el);
              }}
              onClick={(e) => {
                // Safari 点按钮不会给它焦点：自己放上去，展开后焦点仍在这一行
                e.currentTarget.focus();
                toggleGroup(bucket);
              }}
            >
              <span className={`fold-label${toneOfBucket(bucket) ? ` tone-${toneOfBucket(bucket)}` : ''}`}>
                {`${markOf(bucket)} ${bucket} ${agents.length} 个`}
              </span>{' '}
              <span className="fold-arrow">{open ? '▾' : '▸'}</span>
            </button>
            {open ? (
              <div
                className="wk-rows"
                onClick={(e) => {
                  if (!isDisconnected) openFromRow(e, allAgents, fromFull);
                }}
              >
                <WorkerRows agents={agents.map(toRowAgent)} />
              </div>
            ) : null}
            {/* 已完成的这些窗口还开着：折开后在原位给「关闭这 N 个窗口」（2.1 工人栏） */}
            {open && closable.length > 0 ? (
              <Suspense fallback={null}>
                <CloseWindows
                  panes={closable.map((a) => a.pane ?? '').filter((p) => p !== '')}
                  offline={isDisconnected}
                  remote={remote}
                />
              </Suspense>
            ) : null}
          </div>
        );
      })}

      <button
        type="button"
        className="wk-resources"
        disabled={isDisconnected}
        onClick={() => {
          window.location.hash = RESOURCES_HASH;
        }}
      >
        {resourcesLabel}
      </button>
    </section>
  );
}
