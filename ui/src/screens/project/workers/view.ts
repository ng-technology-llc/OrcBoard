/**
 * 项目页「工人」块的纯函数：从看板的项目数据算出概况、工作中的工人、折起的各去向和接力等待数。
 * 只经 model/counts.ts 的 getProjectWorkers 取工人，口径（工作中、状态）沿用 model/rows.ts。
 * 领队不进工人名单（领队在页头，见 project-lanes 规范）。
 */

import type { Agent, Project } from '../../../api/gen/board';
import { getProjectWorkers } from '../../../model/counts';
import { workerIsDoing, workerStatus } from '../../../model/rows';
import type { WorkerRowAgent } from '../../../parts/worker-row';

/** 折起的去向：等待、停滞、状态不明、空闲、已完成待关闭 */
export type FoldKind = 'wait' | 'stuck' | 'unknown' | 'idle' | 'done';

export interface FoldGroup {
  kind: FoldKind;
  mark: string;
  title: string;
  agents: WorkerRowAgent[];
}

export interface WorkersView {
  /** 概况一句：「现在没有工人」或「N 个工作中，共 M 个」 */
  summary: string;
  /** 工作中的工人，逐个直接列出 */
  working: WorkerRowAgent[];
  /** 其余工人按去向折起，只列非空的去向，顺序固定 */
  folds: FoldGroup[];
  /** 接力等待的工单数（进行中的工单里有接力、且没有窗口在工作） */
  relayWaiting: number;
}

const FOLD_ORDER: readonly FoldKind[] = ['wait', 'stuck', 'unknown', 'idle', 'done'];

const FOLD_META: Record<FoldKind, { mark: string; title: string }> = {
  wait: { mark: '○', title: '等待' },
  stuck: { mark: '▲', title: '停滞' },
  unknown: { mark: '▲', title: '状态不明' },
  idle: { mark: '–', title: '空闲' },
  done: { mark: '✓', title: '已完成，待关闭' },
};

/** 领队本人不算工人：角色是领队，或窗格就是项目的领队窗格。 */
export function isLeadAgent(agent: Agent, project: Project): boolean {
  if (agent.role?.kind === 'lead') return true; // copy-ok: 角色标识符
  const leadPane = project.lead?.pane;
  return Boolean(leadPane) && agent.pane === leadPane;
}

/** 项目的工人（不含领队），顺序同看板给出的 all_agents。 */
export function workersOf(project: Project | null | undefined): Agent[] {
  if (!project) return [];
  return getProjectWorkers(project).filter((agent) => !isLeadAgent(agent, project));
}

/**
 * 工人一行的标题只写一次单号：工人一行前面已经有「#单号」，brief 开头若是「角色 #同一单号：」
 * （如「实现 #806：看板说明」），把这一段去掉，只留事情本身。单号不同或没有单号，原样不动。
 */
export function titleBriefOf(agent: Pick<Agent, 'brief' | 'worker_issue'>): string {
  const brief = agent.brief ?? '';
  const issue = agent.worker_issue;
  if (!issue) return brief;
  return brief.replace(new RegExp(`^(?:[^\\s#]{1,2}\\s+)?#${issue}\\s*[：:]\\s*`), '');
}

/**
 * 看板的工人转成工人一行的入参：角色的 kind 必有，缺了就当没有角色。
 * 字段只是 board 里 Agent 的子集，工人一行部件不认识画面。
 */
export function rowAgentOf(agent: Agent): WorkerRowAgent {
  const role = agent.role?.kind ? { kind: agent.role.kind, word: agent.role.word ?? null } : null;
  return { ...agent, role, brief: titleBriefOf(agent) };
}

/** 去向：工作中以外的工人归入哪一折；工作中的不进折。 */
function foldKindOf(agent: Agent): FoldKind | null {
  if (workerIsDoing(agent)) return null;
  const kind = workerStatus(agent);
  if (kind === 'wait' || kind === 'stuck' || kind === 'unknown' || kind === 'idle' || kind === 'done') {
    return kind;
  }
  return 'unknown';
}

/** 进行中工单的一项（看板 glance 的 doing 组） */
export type DoingItem = NonNullable<
  NonNullable<NonNullable<Project['glance']>['groups']>['doing']
>['items'][number];

/** 进行中的工单里，接力在跑、且没有任何窗口在工作的，算接力等待。 */
export function relayWaitingOf(items: readonly DoingItem[]): number {
  return items.filter(
    (item) => Boolean(item.relay) && !(item.windows ?? []).some((w) => w.status === '正在进行'),
  ).length;
}

export function summaryOf(workers: readonly Agent[]): string {
  if (workers.length === 0) return '现在没有工人';
  const working = workers.filter(workerIsDoing).length;
  return `${working} 个工作中，共 ${workers.length} 个`;
}

export function workersViewOf(project: Project | null | undefined): WorkersView {
  const workers = workersOf(project);
  const working = workers.filter(workerIsDoing).map(rowAgentOf);
  const buckets = new Map<FoldKind, WorkerRowAgent[]>();
  for (const agent of workers) {
    const kind = foldKindOf(agent);
    if (kind === null) continue;
    buckets.set(kind, [...(buckets.get(kind) ?? []), rowAgentOf(agent)]);
  }
  const folds: FoldGroup[] = FOLD_ORDER.flatMap((kind) => {
    const agents = buckets.get(kind);
    if (!agents || agents.length === 0) return [];
    return [{ kind, ...FOLD_META[kind], agents }];
  });
  return {
    summary: summaryOf(workers),
    working,
    folds,
    relayWaiting: relayWaitingOf(project?.glance?.groups?.doing?.items ?? []),
  };
}

/** 接力等待的说明行文字 */
export function relayLineOf(count: number): string {
  return `${count} 项工单等待测试完成`;
}

/** 折起行的文字：「○ 等待 2 个」 */
export function foldTextOf(group: FoldGroup): string {
  return `${group.mark} ${group.title} ${group.agents.length} 个`;
}
