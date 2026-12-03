/**
 * 「角色与模型」页的纯数据整理（负责单：S22 / #2441）
 *
 * 角色顺序、角色名、思考档名、降级说明、三档明细、下拉选项（改动和请求的拼法在 rolesDraft.ts）；
 * 模型名一律经 model/modelLabel 换成全站同一个显示名（#1666）。
 * 不数数、不格式化时间、不判定状态（时间用 model/time，文字用 parts/Text）。
 * 依据：docs/design/roles-page.md 第 2 节。
 * 不变式：没有类型断言（as const 除外）；不写任何模型 ID 或 agent 名字面量。
 */

import type { AgentInfo, RoleConfig, SingleConfig } from '../../api/gen/endpoints/roles';
import { modelLabel } from '../../model/modelLabel';

export const ROLE_ORDER: readonly string[] = [
  'lead', // copy-ok: 角色标识符
  'implement',
  'review',
  'test-writer',
  'fixer',
  'research',
  'merge-main',
  'plan',
  'plan-review',
  'judge',
  'prod-evidence',
  'relay',
];

const ROLE_ZH: Readonly<Record<string, string>> = {
  lead: '领队',
  implement: '实现',
  review: '评审',
  'test-writer': '编写测试',
  fixer: '修复',
  research: '调研',
  'merge-main': '合并',
  plan: '计划',
  'plan-review': '计划评审',
  judge: '评判',
  'prod-evidence': '取证',
  relay: '接力',
};

const EFFORT_ZH: Readonly<Record<string, string>> = {
  minimal: '最低',
  low: '低',
  medium: '中',
  high: '高',
  xhigh: '很高',
  max: '最高',
};

export type RiskKey = 'high' | 'normal' | 'low';

const RISKS: readonly { key: RiskKey; caption: string }[] = [
  { key: 'high', caption: '高风险' },
  { key: 'normal', caption: '普通' },
  { key: 'low', caption: '低风险' },
];

export interface RiskLineView {
  label: string;
  model: string;
  effortZh: string;
}

export interface RiskTierView {
  risk: RiskKey;
  caption: string;
  agent: string;
  model: string;
  effort: string;
  effortZh: string;
  fallback: RoleConfig['fallback'];
  kind?: string;
}

export interface RoleRowView {
  key: string;
  roleZh: string;
  /** relay / process 行：只写「接力：不用模型」 */
  noModel: boolean;
  model: string;
  rawModel: string;
  effortZh: string;
  rawEffort: string;
  agent: string;
  kind?: string;
  fallback: RoleConfig['fallback'];
  fallbackText: string;
  isLocal: boolean;
  /** 只读态下三档风险不同时展开的三行明细；相同时为空数组 */
  risks: RiskLineView[];
  /** 可改态下按风险分档的三档明细（三档相同时也不折叠） */
  editableTiers: RiskTierView[];
}

export interface SelectOption {
  value: string;
  display: string;
}

export function effortLabel(effort: string | null | undefined): string {
  if (!effort || effort === 'none') return '';
  return EFFORT_ZH[effort] ?? effort;
}

export function roleLabel(key: string): string {
  return ROLE_ZH[key] ?? key;
}

/** 把模型值换成给人看的名字；none 或空值写「默认」 */
export function displayModel(model: string | null | undefined): string {
  if (!model || model === 'none') return '默认';
  return modelLabel(model);
}

/** 降级说明：「失败时改用 模型 · 思考档、…」 */
export function fallbackLine(list: RoleConfig['fallback']): string {
  if (!list || list.length === 0) return '';
  const parts = list.map((item) => {
    const name = item.model && item.model !== 'none' ? modelLabel(item.model) : (item.name || '默认');
    const ef = effortLabel(item.effort);
    return ef ? `${name} · ${ef}` : name;
  });
  return `失败时改用 ${parts.join('、')}`;
}

function sameConfig(a: SingleConfig | undefined, b: SingleConfig | undefined): boolean {
  if (!a || !b) return false;
  return a.model === b.model && (a.effort ?? null) === (b.effort ?? null);
}

/** 三个风险档配置是否相同（缺档视为相同，与旧页面一致） */
export function risksAreSame(byRisk: RoleConfig['by_risk']): boolean {
  if (!byRisk) return true;
  const h = byRisk.high;
  const n = byRisk.normal;
  const l = byRisk.low;
  if (!h || !n || !l) return true;
  return sameConfig(h, n) && sameConfig(n, l);
}

export function buildRoleRows(roles: Record<string, RoleConfig>): RoleRowView[] {
  const rows: RoleRowView[] = [];
  for (const key of ROLE_ORDER) {
    const role = roles[key];
    if (!role) continue;
    const roleZh = roleLabel(key);
    const isLocal = role.source === 'local';
    if (key === 'relay' || role.kind === 'process') {
      rows.push({
        key,
        roleZh,
        noModel: true,
        model: '',
        rawModel: '',
        effortZh: '',
        rawEffort: '',
        agent: '',
        kind: role.kind,
        fallback: [],
        fallbackText: '',
        isLocal,
        risks: [],
        editableTiers: [],
      });
      continue;
    }
    const risks: RiskLineView[] = [];
    if (!risksAreSame(role.by_risk)) {
      for (const r of RISKS) {
        const cfg = role.by_risk?.[r.key];
        if (!cfg) continue;
        risks.push({ label: r.caption, model: displayModel(cfg.model), effortZh: effortLabel(cfg.effort) });
      }
    }
    const editableTiers: RiskTierView[] = [];
    if (role.by_risk) {
      for (const r of RISKS) {
        const cfg = role.by_risk[r.key];
        if (!cfg) continue;
        editableTiers.push({
          risk: r.key,
          caption: r.caption,
          agent: cfg.agent ?? '',
          model: cfg.model,
          effort: cfg.effort ?? '',
          effortZh: effortLabel(cfg.effort),
          fallback: cfg.fallback,
          kind: cfg.kind,
        });
      }
    }
    rows.push({
      key,
      roleZh,
      noModel: false,
      model: displayModel(role.model),
      rawModel: role.model,
      effortZh: effortLabel(role.effort),
      rawEffort: role.effort ?? '',
      agent: role.agent ?? '',
      kind: role.kind,
      fallback: role.fallback,
      fallbackText: fallbackLine(role.fallback),
      isLocal,
      risks,
      editableTiers,
    });
  }
  return rows;
}

/** agent 下拉项：agent 名在前，后接它的模型显示名和思考档 */
export function buildAgentOptions(agents: Readonly<Record<string, AgentInfo>>): SelectOption[] {
  return Object.entries(agents).map(([name, info]) => {
    const modelText = info.model && info.model !== 'none' ? modelLabel(info.model) : '';
    const effortText = effortLabel(info.effort);
    const detail = [modelText, effortText].filter(Boolean).join(' · ');
    return {
      value: name,
      display: detail ? `${name} · ${detail}` : name,
    };
  });
}

/** 模型下拉项：取 model_options[当前 agent 的 kind]，经 modelLabel 换显示名 */
export function buildModelOptions(
  agentName: string,
  rowKind: string | undefined,
  agents: Readonly<Record<string, AgentInfo>>,
  modelOptions: Readonly<Record<string, string[]>>,
): SelectOption[] {
  const kind = agents[agentName]?.kind ?? rowKind ?? '';
  const list = kind ? (modelOptions[kind] ?? []) : [];
  return list.map((id) => ({
    value: id,
    display: modelLabel(id),
  }));
}

/** 思考档下拉项：取 agents[当前 agent].effort_levels，为空时不画下拉 */
export function buildEffortOptions(
  agentName: string,
  agents: Readonly<Record<string, AgentInfo>>,
): SelectOption[] {
  const levels = agents[agentName]?.effort_levels ?? [];
  return levels.map((lv) => ({
    value: lv,
    display: effortLabel(lv),
  }));
}

/** 页底的模式说明：「当前模式：默认 · 同时工作的工人最多 72 个」 */
export function footText(data: { mode?: string; max_working_workers?: number }): string {
  const mode = data.mode || 'default';
  const modeZh = mode === 'default' ? '默认' : `${mode}模式`;
  const maxWorkers = data.max_working_workers ?? 72;
  return `当前模式：${modeZh} · 同时工作的工人最多 ${maxWorkers} 个`;
}
