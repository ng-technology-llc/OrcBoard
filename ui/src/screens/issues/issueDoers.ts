/**
 * 工单行上写「接单的工人和状态」（#1303，S41b 复验 V-1）。
 *
 * 写法照项目页工单行：「工人名 · 去向」，多人用「，」分开，顺序按接力链。
 * 工人范围与工作台工人块一致（不含领队），去向只经 model/progress 的 whereabouts 判定。
 */

import type { Project } from '../../api/gen/board';
import { getProjectWorkers, isLeadWorker } from '../../model/counts';
import { whereabouts } from '../../model/progress';

export interface IssueDoer {
  name: string;
  /** 去向词，与工作台工人块的去向同一套（工作中、等待领队处理……） */
  word: string;
}

/**
 * 这张工单的接单工人：接力链里的人，按链的顺序；链上找不到的工人跳过。
 * 项目按工单的 ws 找，找不到就没有。
 */
export function issueDoersOf(
  issue: { ws: string | null; chain: readonly string[] },
  projects: readonly Project[],
): IssueDoer[] {
  if (issue.chain.length === 0) return [];
  const project = projects.find((p) => p.id === issue.ws);
  if (!project) return [];
  const byName = new Map(
    getProjectWorkers(project)
      .filter((agent) => !isLeadWorker(agent, project))
      .map((agent) => [agent.name, agent] as const),
  );
  return issue.chain.flatMap((name) => {
    const agent = byName.get(name);
    return agent ? [{ name, word: whereabouts(project, agent).bucket }] : [];
  });
}

/** 工单行上那一行的文字：「worker-1 · 工作中，worker-2 · 等待领队处理」；没有人则为空串 */
export function doersLineOf(doers: readonly IssueDoer[]): string {
  return doers.map((d) => `${d.name} · ${d.word}`).join('，');
}
