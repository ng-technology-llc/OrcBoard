/**
 * 详情侧栏的打开目标：读地址里的 `detail` 参数，再到看板数据里找到对应的任务或工人。
 *
 * 地址写法：`detail=task:<事项编号>` 或 `detail=worker:<窗格名>`。
 * 纯函数，不做请求，不读时钟。
 * 不变式：没有类型断言（as const 除外）。
 */

import type { Agent, Board, Project, Row } from '../../api/types';
import { isRow } from '../../model/rows';

export type DetailTarget =
  | { kind: 'task'; id: string }
  | { kind: 'worker'; pane: string };

/** 解析 `task:<id>` / `worker:<pane>`；格式不对返回 null（侧栏不打开）。 */
export function parseDetailParam(raw: string | null | undefined): DetailTarget | null {
  if (!raw) return null;
  const sep = raw.indexOf(':');
  if (sep <= 0) return null;
  const kind = raw.slice(0, sep);
  const value = raw.slice(sep + 1).trim();
  if (!value) return null;
  if (kind === 'task') return { kind: 'task', id: value };
  if (kind === 'worker') return { kind: 'worker', pane: value };
  return null;
}

/** 从地址里取 `detail` 参数：先看 `#/页面?...` 里的查询，再看普通查询串。 */
export function readDetailParam(loc: { search: string; hash: string }): string | null {
  const hashQuery = loc.hash.includes('?') ? loc.hash.slice(loc.hash.indexOf('?')) : '';
  for (const source of [hashQuery, loc.search]) {
    const value = new URLSearchParams(source).get('detail');
    if (value) return value;
  }
  return null;
}

/** 看板里的项目清单（看板还没采到第一轮时为空）。 */
export function projectsOf(board: Board | undefined): Project[] {
  return board?.board?.projects ?? [];
}

export interface FoundTask {
  /** 工作区（项目）标识，动作要带 */
  ws: string;
  row: Row;
}

export interface FoundWorker {
  /** 工作区（项目）标识；未归属的远程 agent（只在 board.machines[*].agents 里，#2616）为空串 */
  ws: string;
  agent: Agent;
}

/** 在看板的所有项目里找事项。 */
export function findTask(board: Board | undefined, id: string): FoundTask | null {
  for (const project of projectsOf(board)) {
    for (const item of project.rows) {
      if (isRow(item) && item.id === id) {
        return { ws: project.id, row: item };
      }
    }
  }
  return null;
}

/**
 * 在看板的所有项目里找工人：先看项目的工人清单，再看事项下挂的工人；
 * 都没有时再看远程机器上未归属的 agent（board.machines[*].agents，#2616），这时 ws 为空串。
 */
export function findWorker(board: Board | undefined, pane: string): FoundWorker | null {
  const projects = projectsOf(board);
  for (const project of projects) {
    for (const agent of project.all_agents) {
      if (agent.pane === pane) {
        return { ws: project.id, agent };
      }
    }
  }
  for (const project of projects) {
    for (const item of project.rows) {
      if (!isRow(item)) continue;
      for (const entry of item.agents) {
        if (typeof entry !== 'string' && entry.pane === pane) {
          return { ws: project.id, agent: agentFromRowEntry(entry) };
        }
      }
    }
  }
  for (const machine of board?.board?.machines ?? []) {
    for (const agent of machine.agents ?? []) {
      if (agent.pane === pane) return { ws: '', agent };
    }
  }
  return null;
}

/**
 * 事项下挂的工人条目只有部分字段（没有 title、brief 之类），这里补成 Agent 的形状，
 * 缺的字段给保守默认值，界面按空值处理。
 */
function agentFromRowEntry(entry: Exclude<Row['agents'][number], string>): Agent {
  return {
    pane: entry.pane,
    name: entry.name,
    named: true,
    worker: false,
    kind: 'agent',
    model: entry.model ?? null,
    harness: entry.harness ?? null,
    cross: entry.cross,
    role: typeof entry.role === 'object' ? entry.role : null,
    title: '',
    brief: '',
    status: entry.status,
    label: '',
    needs_you: false,
    decide: false,
    for_seconds: 0,
    exact: false,
    alert: false,
    asked: false,
    tab_label: null,
    waiting_background: entry.waiting_background ?? 0,
    activity: null,
    detail: '',
    type: 'agent',
    group: '',
    quota: entry.quota ?? null,
  };
}

/**
 * 这次详情是不是从「完整简报」里点开的（`from=full`，3.7）：是的话左上角给「‹ 返回」，
 * 返回时原地还原完整简报，焦点回到刚才点的那个工人。
 * 读法和 readDetailParam 一样：先看 `#/页面?...` 里的查询，再看普通查询串。
 */
export function readFromFull(loc: { search: string; hash: string }): boolean {
  const hashQuery = loc.hash.includes('?') ? loc.hash.slice(loc.hash.indexOf('?')) : '';
  for (const source of [hashQuery, loc.search]) {
    if (new URLSearchParams(source).get('from') === 'full') return true;
  }
  return false;
}
