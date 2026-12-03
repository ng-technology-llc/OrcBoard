/**
 * 「远程机器」弹层的文字（#2613）：照 board.machines（#2612）逐台一行，纯函数，界面不自算。
 * 展开一台列出它上面的 agent（#2616）：machineAgentsView。
 * 机器下挂着的「不确定」「未送达」条目（#2621）：heldOf、heldCount、heldReceiver。
 *
 * - 状态只照 state 写，不按时刻或报错自己判断在线与否；agent 数只照 agent_count 写，不自己数。
 * - 相对时间用 model/time.ts 的 ago()，不另写。
 * - 「连不上」「从没连上」是定好的状态用语（#2613），写它们的行带 copy-ok。
 * 不变式：没有类型断言（as const 除外）。
 */

import type { Board } from '../../api/types';
import { ago, type TimeInput } from '../../model/time';

/** board.machines 的一项（由 board.schema.json 生成的类型） */
export type Machine = NonNullable<NonNullable<Board['board']>['machines']>[number];

/** 机器或领队下挂着的发件箱条目（由 board.schema.json 生成的类型，#2622） */
export type HeldItem = NonNullable<Machine['held']>['items'][number];

/** 展开一台机器时只读项目的这几个字段（board.projects[*] 原样传进来即可） */
export interface MachineProjectLike {
  id: string;
  name: string;
  all_agents: readonly { pane: string; name: string }[];
}

/** 展开一台机器后的一行 agent（#2616） */
export interface MachineAgentLine {
  /** 远程窗格号，写成 <机器>/<远程窗格号> */
  pane: string;
  /** agent 名：归到项目的到那个项目的 all_agents 里按窗格号取，未归属的取行里的 name */
  name: string;
  /** 归到的项目 id；未归属为 null */
  project: string | null;
  /** 归到的项目名；未归属为 null */
  projectName: string | null;
  /** 未归属的写「未归属」，归到项目的为 null */
  mark: string | null;
}

export interface MachineAgentsView {
  /** offline 的机器写「最后连上 <相对时间> 时的情况」，其余为 null */
  note: string | null;
  /** 先归到项目的（照 assigned 的顺序），再未归属的（照 agents 的顺序） */
  agents: MachineAgentLine[];
}

export const UNASSIGNED_MARK = '未归属';

export interface MachineLine {
  /** 机器名，machines[i].label 原样 */
  label: string;
  /** machines[i].state 原样（界面只拿它挑样式） */
  state: Machine['state'];
  /** 状态一句：在线、连不上 · 最后连上 <相对时间>、正在查、已停用 */
  status: string;
  /** 「N 个 agent」，offline 时后接「（最后连上时）」；agent_count 为 null 时不写数 */
  agents: string | null;
  /** 最后一次失败的原因（后台已脱敏），原样 */
  error: string | null;
}

export interface MachinesView {
  lines: MachineLine[];
  /** 没有机器时的一句；有机器时为 null */
  empty: string | null;
}

export const MACHINES_EMPTY = 'Herdr 里没有存远程机器。';

function statusText(m: Machine, now: TimeInput): string {
  switch (m.state) {
    case 'online':
      return '在线';
    case 'offline':
      return m.last_ok_at == null
        ? '连不上 · 从没连上' // copy-ok: 定好的状态用语（#2613）
        : `连不上 · 最后连上 ${ago(m.last_ok_at, now)}`; // copy-ok: 定好的状态用语（#2613）
    case 'checking':
      return '正在查';
    case 'disabled':
      return '已停用';
  }
}

function agentsText(m: Machine): string | null {
  if (m.agent_count == null) return null;
  const n = `${m.agent_count} 个 agent`;
  return m.state === 'offline' ? `${n}（最后连上时）` : n;
}

export function machinesView(machines: readonly Machine[] | null | undefined, now?: TimeInput): MachinesView {
  const list = machines ?? [];
  if (list.length === 0) return { lines: [], empty: MACHINES_EMPTY };
  const at = now ?? Date.now();
  return {
    lines: list.map((m) => ({
      label: m.label,
      state: m.state,
      status: statusText(m, at),
      agents: agentsText(m),
      error: m.error,
    })),
    empty: null,
  };
}

/**
 * 展开一台机器（#2616）：列出它上面的全部 agent，先 assigned 再 agents，各照原顺序，不重排。
 * offline 的机器列的是最后连上时的样子，顶上一句「最后连上 <相对时间> 时的情况」。
 * 机器上没有 agents、assigned 两个键（#2615 以前的后台）时当作空。
 */
export function machineAgentsView(
  machine: Machine,
  projects: readonly MachineProjectLike[] | null | undefined,
  now?: TimeInput,
): MachineAgentsView {
  const list = projects ?? [];
  const assigned = (machine.assigned ?? []).map((a): MachineAgentLine => {
    const project = list.find((p) => p.id === a.project);
    const row = project?.all_agents.find((r) => r.pane === a.pane);
    return {
      pane: a.pane,
      name: row?.name ?? a.pane,
      project: a.project,
      projectName: project?.name ?? null,
      mark: null,
    };
  });
  const loose = (machine.agents ?? []).map((a): MachineAgentLine => ({
    pane: a.pane,
    name: a.name,
    project: null,
    projectName: null,
    mark: UNASSIGNED_MARK,
  }));
  const note =
    machine.state === 'offline' && machine.last_ok_at != null
      ? `最后连上 ${ago(machine.last_ok_at, now ?? Date.now())} 时的情况`
      : null;
  return { note, agents: [...assigned, ...loose] };
}

function isHeldStatus(status: HeldItem['status']): boolean {
  return status === 'uncertain' || status === 'undelivered';
}

/**
 * 一台机器下挂着的「不确定」「未送达」条目（#2621）：从 machine.held.items 原样过滤，
 * 没有 held 字段或为空时返回空数组。
 */
export function heldOf(machine: Machine | null | undefined): HeldItem[] {
  const items = machine?.held?.items;
  if (!items || items.length === 0) return [];
  return items.filter((item) => isHeldStatus(item.status));
}

/**
 * 全部机器下的「不确定」「未送达」条目总数（#2621）：只数 board.machines[*].held，
 * 挂在项目 lead.held 的远程条目已计入待你决定，不重复数；机器离线本身不算条目。
 */
export function heldCount(board: Board | null | undefined): number {
  let total = 0;
  for (const machine of board?.board?.machines ?? []) {
    total += heldOf(machine).length;
  }
  return total;
}

/**
 * 条目窗格对应的收件人名字（#2621）：先找该机未归属 agent 的 name，再找归属项目的 all_agents，
 * 找不到时退回窗格号本身，避免 HeldCard 退成「领队收到了」。
 */
export function heldReceiver(
  machine: Machine | undefined,
  projects: readonly MachineProjectLike[] | null | undefined,
  pane: string,
): string {
  const looseName = machine?.agents?.find((a) => a.pane === pane)?.name;
  if (looseName && looseName.trim()) return looseName;
  const list = projects ?? [];
  const assigned = machine?.assigned?.find((a) => a.pane === pane);
  if (assigned) {
    const project = list.find((p) => p.id === assigned.project);
    const row = project?.all_agents.find((r) => r.pane === pane);
    if (row && row.name.trim()) return row.name;
  }
  for (const project of list) {
    const row = project.all_agents.find((r) => r.pane === pane);
    if (row && row.name.trim()) return row.name;
  }
  return pane;
}
