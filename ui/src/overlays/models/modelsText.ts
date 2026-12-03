/**
 * 模型设置对话框的纯函数：文字、分组、统计行（无 React，便于单测）
 *
 * 数据来源：/api/models 回包（docs/contract/schemas/endpoints/models.schema.json）。
 * 任务名与说明一律取回包的 label、note，不在这里写死任务表。
 * 不变式：没有类型断言（as const 除外）。
 */

import type { ApiModels } from '../../api/gen/endpoints/models';
import { modelLabel } from '../../model/modelLabel';

/** 对话框里任务行的显示顺序；与契约 jobs 的键一致。 */
export const JOB_ORDER = [
  'brief',
  'replies',
  'titles',
  'summaries',
  'tasks',
  'tidy',
  'fallback',
] as const;

export type JobKey = (typeof JOB_ORDER)[number];

/** 下拉框里的一个模型（契约 ModelInfo 的结构子集）。 */
export interface ModelOption {
  id: string;
  provider: string;
  name: string;
  avg_seconds: number | null;
  failed: number;
  /** 这个模型在本用途里近 24 小时失败次数（备用模型与顶层列表按全部用途合计） */
  failed_24h?: number;
  /** 近 24 小时最后一次失败的原因；没失败过时不带 */
  last_error?: string;
}

/** 任务行需要的字段（Job、TidyJob、FallbackJob 都满足）。 */
export interface JobView {
  label: string;
  note: string;
  model: string;
  available: readonly ModelOption[];
  direct_missing?: boolean;
  same_as?: readonly string[];
}

const PROVIDER_GROUP: Readonly<Record<string, string>> = {
  claude: 'Claude',
  agy: 'agy',
  codex: 'Codex',
  direct: '直连',
};

/** 平均耗时：没有统计时返回空串，不写「平均」。 */
export function formatAvgTime(sec: number | null): string {
  if (sec === null || Number.isNaN(sec)) return '';
  const total = Math.round(sec);
  const m = Math.floor(total / 60);
  const s = total % 60;
  if (m > 0) {
    return s > 0 ? `平均 ${m} 分 ${s} 秒` : `平均 ${m} 分钟`;
  }
  return `平均 ${s} 秒`;
}

/** 直连选项写作「直连 · 名字」，其余只写模型名。 */
export function optionLabel(item: ModelOption): string {
  const name = item.name || item.id;
  // 直连模型名是 Owner 自己配的，原样写；其余经 model/modelLabel，和角色页、领队面板同一个写法（#1666）
  return item.provider === 'direct' ? `直连 · ${name}` : modelLabel(name);
}

/** 与执行任务的 agent 共用额度的模型。 */
export function sharesQuota(item: ModelOption): boolean {
  return item.provider === 'agy' || item.id === 'claude:opus' || item.id === 'claude:fable';
}

export function quotaText(item: ModelOption): string {
  return sharesQuota(item) ? '与执行任务的 agent 共用额度' : '不与执行任务的 agent 共用额度';
}

/** 下拉框下方一行：平均耗时、今天失败次数、额度影响；没有的项不写。 */
export function statLine(item: ModelOption | undefined): string {
  if (!item) return '';
  const failed = item.failed > 0 ? `今天失败 ${item.failed} 次` : '';
  return [formatAvgTime(item.avg_seconds), failed, quotaText(item)].filter(Boolean).join(' · ');
}

/**
 * 近 24 小时失败提示（任务项下方，琥珀色）：读当前所选模型上的次数（后台按用途写在每个可选模型上），
 * 次数大于 0 才写；有原因时接在次数后面；没有所选模型、字段缺失或次数为 0 时返回空串。
 */
export function recentFailText(model: Pick<ModelOption, 'failed_24h' | 'last_error'> | undefined): string {
  const n = model?.failed_24h ?? 0;
  if (n <= 0) return '';
  const reason = model?.last_error ? `：${model.last_error}` : '';
  return `▲ 近 24 小时失败 ${n} 次${reason}`;
}

/** 备用模型与哪些用途同模型时的说明；没有时返回空串（这一句不出现）。 */
export function sameAsNote(labels: readonly string[]): string {
  if (labels.length === 0) return '';
  return `与「${labels.join('」「')}」所选相同，出错时无法改用其他模型`;
}

/** 按提供方分组，保持回包里的先后顺序。 */
export function groupOptions(
  options: readonly ModelOption[],
): Array<{ group: string; items: ModelOption[] }> {
  const groups: Array<{ group: string; items: ModelOption[] }> = [];
  for (const item of options) {
    const group = PROVIDER_GROUP[item.provider] ?? (item.provider || '其他');
    const hit = groups.find((g) => g.group === group);
    if (hit) hit.items.push(item);
    else groups.push({ group, items: [item] });
  }
  return groups;
}

/** 当前模型名；全局列表里找不到时直接显示标识。 */
export function modelName(list: readonly ModelOption[], id: string): string {
  const hit = list.find((m) => m.id === id);
  if (!hit) return id;
  const name = hit.name || hit.id;
  return hit.provider === 'direct' ? name : modelLabel(name);
}

/** 乐观更新用：把一项用途的模型换成新值，返回新对象（不改入参）。 */
export function withModel(data: ApiModels, key: JobKey, model: string): ApiModels {
  const j = data.jobs;
  const jobs: ApiModels['jobs'] = { ...j };
  switch (key) {
    case 'brief':
      jobs.brief = { ...j.brief, model };
      break;
    case 'replies':
      jobs.replies = { ...j.replies, model };
      break;
    case 'titles':
      jobs.titles = { ...j.titles, model };
      break;
    case 'summaries':
      jobs.summaries = { ...j.summaries, model };
      break;
    case 'tasks':
      jobs.tasks = { ...j.tasks, model };
      break;
    case 'tidy':
      jobs.tidy = { ...j.tidy, model };
      break;
    case 'fallback':
      jobs.fallback = { ...j.fallback, model };
      break;
  }
  return { ...data, jobs };
}

/** 钥匙串里存密钥的终端命令（文档 docs/direct-endpoint.md 同一条）；面板不收密钥，只在这里告诉怎么放。 */
export const KEY_COMMAND = 'security add-generic-password -s orcboard-direct -a "$USER" -w';

/** 地址还没保存时的密钥说明：这时后台不查钥匙串，只告诉密钥放哪、怎么放（命令用 KEY_COMMAND）。 */
export const KEY_PENDING_TEXT = '密钥：不在页面填写，放在系统钥匙串，在终端执行';

/** 密钥状态一行的开头：只说有没有，不显示值。 */
export function keyStatusText(keySet: boolean): string {
  return keySet ? '密钥：已配置' : '密钥：未配置，在终端执行';
}

/** 密钥由认证命令提供时的一行（#2090）：命令路径和这条命令最近一次取用的结果（null = 看板启动后还没运行过它）；不显示密钥。 */
export function keyCommandText(command: string, ok: boolean | null): string {
  const last = ok === null ? '启动后未取用' : ok ? '最近一次取用成功' : '最近一次取用失败';
  return `密钥：由命令提供（${command}）。${last}`;
}

/** 清空地址后，退回默认模型的用途；没有退回的用途时返回空串（这一句不出现）。 */
export function revertedText(reverted: readonly { label: string }[]): string {
  if (reverted.length === 0) return '';
  return `已退回默认模型：${reverted.map((r) => r.label).join('、')}`;
}

/** 保存地址时交给后台的字段（输入框里的文字）；认证命令留空就不带。 */
export interface DirectDraft {
  url: string;
  model: string;
  timeout: string;
  /** 认证命令的可执行文件路径（#2090）；没有这一栏或留空时请求体不带 key_command */
  keyCommand?: string;
}

export interface DirectSaveBody {
  direct: { url: string; model: string; timeout: number | null; key_command?: string };
}

/** 输入框里的文字换成请求体；超时不是正数时返回错误文字。地址留空就是清空，模型名、超时和认证命令一并忽略。 */
export function directSaveBody(draft: DirectDraft): { body: DirectSaveBody } | { error: string } {
  const url = draft.url.trim();
  if (url === '') return { body: { direct: { url: '', model: '', timeout: null } } };
  const raw = draft.timeout.trim();
  const timeout = raw === '' ? null : Number(raw);
  if (timeout !== null && (!Number.isFinite(timeout) || timeout <= 0)) return { error: '超时要写成大于 0 的秒数，或者留空' };
  const keyCommand = (draft.keyCommand ?? '').trim();
  const direct = { url, model: draft.model.trim(), timeout };
  return { body: { direct: keyCommand === '' ? direct : { ...direct, key_command: keyCommand } } };
}
