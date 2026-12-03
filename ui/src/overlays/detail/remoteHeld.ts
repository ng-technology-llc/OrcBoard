/**
 * 远程 agent 详情侧栏发话框下的「不确定」「未送达」条目（#2619）。
 *
 * 从看板的 projects[*].lead.held.items 与 machines[*].held.items（#2622）里取
 * pane 等于目标窗格、status 为 uncertain 或 undelivered 的条目，按 created_at 升序排。
 * 纯函数，不做请求，不判重（后台每条只挂一处，#2617 第 4 条）。
 * 不变式：没有类型断言（as const 除外）。
 */

import type { Board } from '../../api/types';

type Machine = NonNullable<NonNullable<Board['board']>['machines']>[number];
/** 发件箱条目（lead.held 与 machines[*].held 共用一份定义，#2622） */
export type HeldItem = NonNullable<Machine['held']>['items'][number];

function isHeldStatus(status: HeldItem['status']): boolean {
  return status === 'uncertain' || status === 'undelivered';
}

function createdAtMs(item: HeldItem): number {
  const ms = item.created_at ? Date.parse(item.created_at) : Number.NaN;
  return Number.isFinite(ms) ? ms : Number.POSITIVE_INFINITY;
}

/** 取发给目标窗格且处于 uncertain / undelivered 的发件箱条目，按 created_at 早的在前。 */
export function remoteHeldFor(board: Board | undefined, pane: string): HeldItem[] {
  const root = board?.board;
  if (!root || !pane) return [];
  const items: HeldItem[] = [];
  for (const project of root.projects ?? []) {
    for (const item of project.lead?.held?.items ?? []) {
      if (item.pane === pane && isHeldStatus(item.status)) items.push(item);
    }
  }
  for (const machine of root.machines ?? []) {
    for (const item of machine.held?.items ?? []) {
      if (item.pane === pane && isHeldStatus(item.status)) items.push(item);
    }
  }
  items.sort((a, b) => {
    const ta = createdAtMs(a);
    const tb = createdAtMs(b);
    return ta === tb ? 0 : ta - tb;
  });
  return items;
}
