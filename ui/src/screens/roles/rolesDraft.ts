/**
 * 「角色与模型」页改完点「应用」的纯函数（#2676）：一组格子怎么从表里来、改过哪几格、往 apply 里放什么、表变了以后改动怎么留。
 *
 * 一组 = 一个可改角色，分风险的角色一档一组。改动只记和表里不一样的格子，未改的格子始终跟着表走。
 * 备用格的「不用」是空串；思考档 '' 和 'none' 都是「默认」，算一样。
 * 依据：docs/design/roles-page.md 第 2、3 节。
 * 不变式：没有类型断言（as const 除外）；不写任何模型 ID 或 agent 名字面量。
 */

import type { RolesChange } from '../../actions/roles';
import type { AgentInfo, RoleConfig } from '../../api/gen/endpoints/roles';
import { fallbackLine, type RiskKey, type RoleRowView } from './roleView';

export interface GroupCells {
  agent: string;
  model: string;
  effort: string;
  fallback1: string;
  fallback2: string;
}

export type CellKey = keyof GroupCells;
type Agents = Readonly<Record<string, AgentInfo>>;
type Edits = Partial<GroupCells>;
type GroupChange = Extract<RolesChange, { reset?: undefined }>;

const CELL_KEYS = ['agent', 'model', 'effort', 'fallback1', 'fallback2'] as const;

export interface RoleGroup {
  /** 改动按它记：角色名，分风险的再加档位 */
  key: string;
  role: string;
  risk?: RiskKey;
  caption?: string;
  kind?: string;
  base: GroupCells;
  /** 备用不能用两个下拉写时（超过两个、有不是 agent 名的写法）只显示的文字；能写时为 null */
  fixedFallback: string | null;
}

export interface RolesDraft {
  edits: Readonly<Record<string, Edits>>;
  /** 点过「恢复默认」的角色 */
  resets: readonly string[];
}

export const EMPTY_DRAFT: RolesDraft = { edits: {}, resets: [] };

const orNone = (value: string): string => value || 'none';

export function fallbackCells(
  list: RoleConfig['fallback'],
  agents: Agents,
): Pick<GroupCells, 'fallback1' | 'fallback2'> | null {
  const names = (list ?? []).map((item) => item.name);
  if (names.length > 2 || names.some((name) => !(name in agents))) return null;
  return { fallback1: names[0] ?? '', fallback2: names[1] ?? '' };
}

/** 一行画几组：分风险的三档各一组，其余一组；接力没有 */
export function roleGroups(row: RoleRowView, agents: Agents): RoleGroup[] {
  if (row.noModel) return [];
  const build = (
    cfg: { agent: string; model: string; effort: string; fallback: RoleConfig['fallback']; kind?: string },
    tier?: { risk: RiskKey; caption: string },
  ): RoleGroup => {
    const pair = fallbackCells(cfg.fallback, agents);
    return {
      key: tier ? `${row.key}/${tier.risk}` : row.key,
      role: row.key,
      ...tier,
      kind: cfg.kind ?? row.kind,
      base: {
        agent: cfg.agent,
        model: cfg.model,
        effort: cfg.effort,
        fallback1: pair?.fallback1 ?? '',
        fallback2: pair?.fallback2 ?? '',
      },
      fixedFallback: pair ? null : fallbackLine(cfg.fallback),
    };
  };
  if (row.editableTiers.length === 0) {
    return [build({ agent: row.agent, model: row.rawModel, effort: row.rawEffort, fallback: row.fallback, kind: row.kind })];
  }
  return row.editableTiers.map((tier) => build(tier, { risk: tier.risk, caption: tier.caption }));
}

/** 换「用谁」：模型回到「默认」；新 agent 不支持当前思考档时思考档也回到「默认」；备用不动 */
export function switchAgent(cells: GroupCells, nextAgent: string, agents: Agents): GroupCells {
  const levels = agents[nextAgent]?.effort_levels ?? [];
  const effort = orNone(cells.effort) === 'none' || levels.includes(cells.effort) ? cells.effort : 'none';
  return { ...cells, agent: nextAgent, model: 'none', effort };
}

/** 改一格。「用谁」换回表里的那个时，模型和思考档也回到表里的值 */
export function editCell(base: GroupCells, cells: GroupCells, key: CellKey, value: string, agents: Agents): GroupCells {
  if (key !== 'agent') return { ...cells, [key]: value };
  if (value === base.agent) return { ...cells, agent: base.agent, model: base.model, effort: base.effort };
  return switchAgent(cells, value, agents);
}

/** 用谁那一格定下以后，模型格和思考档格不另选时的值：未换是表里的值，换过是「默认」 */
export function startCells(base: GroupCells, cells: GroupCells, agents: Agents): GroupCells {
  return cells.agent === base.agent ? base : switchAgent(base, cells.agent, agents);
}

export function changedCells(base: GroupCells, draft: GroupCells): readonly CellKey[] {
  return CELL_KEYS.filter((key) =>
    key === 'effort' ? orNone(base.effort) !== orNone(draft.effort) : base[key] !== draft[key],
  );
}

export function buildGroupChange(input: {
  role: string;
  risk?: RiskKey;
  base: GroupCells;
  draft: GroupCells;
}): GroupChange | null {
  const { role, risk, base, draft } = input;
  const changed = changedCells(base, draft);
  if (changed.length === 0) return null;
  const change: GroupChange = risk ? { role, risk } : { role };
  if (changed.includes('agent')) change.agent = draft.agent;
  if (changed.includes('agent') || changed.includes('model')) change.model = orNone(draft.model);
  if (changed.includes('effort')) change.effort = orNone(draft.effort);
  if (changed.includes('fallback1') || changed.includes('fallback2')) {
    change.fallback = [draft.fallback1, draft.fallback2].filter((name) => name !== '');
  }
  return change;
}

/** 这一组现在显示的格子：表里的值盖上改动；点过「恢复默认」的角色没有改动 */
export function cellsOf(group: RoleGroup, draft: RolesDraft): GroupCells {
  return { ...group.base, ...draft.edits[group.key] };
}

/** 记下一组改成了什么；和表里一样的格子不记 */
export function withCells(draft: RolesDraft, group: RoleGroup, cells: GroupCells): RolesDraft {
  const { [group.key]: _old, ...rest } = draft.edits;
  const own: Edits = {};
  for (const key of changedCells(group.base, cells)) own[key] = cells[key];
  return { ...draft, edits: Object.keys(own).length > 0 ? { ...rest, [group.key]: own } : rest };
}

/** 「恢复默认」和「取消恢复」来回；点「恢复默认」时这一行已改的格子回到表里的值 */
export function toggleReset(draft: RolesDraft, role: string, groups: readonly RoleGroup[]): RolesDraft {
  if (draft.resets.includes(role)) return { ...draft, resets: draft.resets.filter((r) => r !== role) };
  const own = new Set(groups.filter((g) => g.role === role).map((g) => g.key));
  return {
    edits: Object.fromEntries(Object.entries(draft.edits).filter(([key]) => !own.has(key))),
    resets: [...draft.resets, role],
  };
}

/** 表换了一份：和新表一样的格子不再算改动，其余改动保留；已经是默认的行不用再恢复 */
export function reconcile(
  draft: RolesDraft,
  groups: readonly RoleGroup[],
  localRoles: readonly string[],
): RolesDraft {
  let next: RolesDraft = { edits: {}, resets: draft.resets.filter((role) => localRoles.includes(role)) };
  for (const group of groups) {
    const own = draft.edits[group.key];
    if (!own) continue;
    const cells = cellsOf(group, draft);
    if (own.agent === group.base.agent) {
      // 别处已经换成同一个 agent：跟着回到「默认」的两格也算换好了
      if (own.model === 'none') cells.model = group.base.model;
      if (own.effort === 'none') cells.effort = group.base.effort;
    }
    if (group.fixedFallback !== null) {
      cells.fallback1 = group.base.fallback1;
      cells.fallback2 = group.base.fallback2;
    }
    next = withCells(next, group, cells);
  }
  return next;
}

export function countChanges(draft: RolesDraft): number {
  return Object.values(draft.edits).reduce((sum, own) => sum + Object.keys(own).length, draft.resets.length);
}

/** 全部改动拼成一次 apply 的 changes */
export function buildChanges(draft: RolesDraft, groups: readonly RoleGroup[]): RolesChange[] {
  const changes: RolesChange[] = draft.resets.map((role) => ({ role, reset: true }));
  for (const group of groups) {
    const change = buildGroupChange({ role: group.role, risk: group.risk, base: group.base, draft: cellsOf(group, draft) });
    if (change) changes.push(change);
  }
  return changes;
}
