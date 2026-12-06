/**
 * 工作台页头与领队简报的纯函数：生成状态、超时、时刻、领队元信息。
 * 不引用 React，不做类型断言（as const 除外）。
 */

import type { Lead, Project } from '../../../api/types';
import { getLeadHealth, type LeadInspectStatus, type LeadMonitorLevel } from '../../../api/guards';
import { doingLine } from '../../../model/progress';
import type { StatusTone } from '../../../model/status';
import { clock, type TimeInput } from '../../../model/time';

/** 简报生成超过这个时长算超时（3 分钟）。 */
export const BRIEF_TIMEOUT_MS = 180_000;

/** 去掉 null 的领队数据（看板里 lead 可能为 null，只有有领队时才渲染页头）。 */
export type LeadData = NonNullable<Lead>;

export type LeadReport = NonNullable<LeadData['report']>;

/** 简报底部的整理时刻；时刻无效时降级为「根据最近的对话整理」。 */
export function coveredLabel(covered: string | null | undefined): string {
  const time = clock(covered);
  return time ? `根据 ${time} 的对话整理` : '根据最近的对话整理';
}

export interface GenerationView {
  /** 排队或运行中。 */
  active: boolean;
  /** 运行中且超过 3 分钟。 */
  timedOut: boolean;
  /** 出错或超时：这一轮生成没有成功。 */
  failed: boolean;
  /** 失败原因（一句话），没有失败时为空串。 */
  reason: string;
  /** 已运行秒数；不在运行中时为 null。 */
  sinceSeconds: number | null;
}

/**
 * 从领队的 report_status 与 report_error 判定简报生成状态。
 * 只读后台给的字段，不在页面上记状态。
 */
export function generationView(lead: LeadData, nowMs: number): GenerationView {
  const status = lead.report_status ?? null;
  const active = status !== null && (status.state === 'running' || status.state === 'queued');
  const sinceMs = status ? Date.parse(status.since) : Number.NaN;
  const hasSince = Number.isFinite(sinceMs);
  const timedOut = active && hasSince && nowMs - sinceMs >= BRIEF_TIMEOUT_MS;
  const error = (lead.report_error ?? '').trim();
  const failed = error !== '' || timedOut;
  let reason = '';
  if (error) {
    reason = `新简报生成失败：${error.slice(0, 60)}`;
  } else if (timedOut) {
    reason = '新简报超过 3 分钟仍未生成';
  }
  const sinceSeconds = active && hasSince ? Math.max(0, Math.floor((nowMs - sinceMs) / 1000)) : null;
  return { active, timedOut, failed, reason, sinceSeconds };
}

export interface LeadMeta {
  /** 标签页名；与领队同名或缺省时为 null。 */
  tab: string | null;
  /** 上下文占用百分比；没有数据时为 null。 */
  context: number | null;
  /** 上下文用量文字，如 331k/1M；没有时为 null。 */
  contextUsed: string | null;
}

export function leadMeta(lead: LeadData): LeadMeta {
  const tabRaw = (lead.tab_label ?? '').trim();
  const tab = tabRaw !== '' && tabRaw !== lead.name ? tabRaw : null;
  const context = typeof lead.context === 'number' && Number.isFinite(lead.context) ? lead.context : null;
  const used = (lead.context_used ?? '').trim();
  return { tab, context, contextUsed: used === '' ? null : used };
}

/** 元信息三项全空时整个元信息区隐藏。 */
export function hasLeadMeta(meta: LeadMeta): boolean {
  return meta.tab !== null || meta.context !== null || meta.contextUsed !== null;
}

/** 备用模型生成时的说明：从哪个模型失败、现在由谁写的、失败原因。 */
export interface FallbackView {
  from: string;
  error: string;
}

export function fallbackView(report: LeadReport): FallbackView | null {
  const fb = report.fallback;
  if (!fb) return null;
  if (typeof fb === 'string') return { from: fb, error: '' };
  return { from: fb.from, error: fb.error ?? '' };
}

/** 简报底部的用量文字；没有元数据时返回 null，不显示。 */
export function usageText(report: LeadReport): string | null {
  const tokens = report.meta?.input_tokens;
  if (typeof tokens !== 'number' || !Number.isFinite(tokens)) return null;
  return `输入 ${tokens} Token`;
}

/** 待你决定的事项描述；没有时返回空数组，整块不渲染。 */
export function decisionItems(lead: LeadData): string[] {
  return (lead.waiting_owner ?? []).map((w) => w.text).filter((t) => t.trim() !== '');
}

/**
 * 简报「最近完成 N 项」的链接：工单页现成的「近 7 天关闭」筛选带上本项目（`#issues?p=<ws>&closed=1`，
 * 和工单页 hashFromFilters、项目页台账的写法一致；成果页已拿掉，#2011）。
 */
export function recentDoneHref(ws: string): string {
  return `#issues?p=${encodeURIComponent(ws)}&closed=1`;
}

/**
 * 最近完成的事项数：本项目账本（`done_log`，「最近完成」那一组的来源，近 7 天的窗口）有几项就写几项；
 * 看板里还没有账本时退回报告里的 done 列表（旧简报数据）。
 */
export function recentDoneCount(
  report: LeadReport,
  doneLog: readonly unknown[] | null | undefined,
): number {
  if (Array.isArray(doneLog) && doneLog.length > 0) return doneLog.length;
  return Array.isArray(report.done) ? report.done.length : 0;
}

/** 领队换过模型时状态条上的一句：「模型 <时刻> 起改为 <模型名>」（#1179）。 */
export interface ModelChangeView {
  /** 本地时区的时刻（同一天 HH:MM，跨天带日期、跨年带年份）：新模型开始使用的时刻。 */
  since: string;
  /** 新模型名（领队当前的模型）。 */
  model: string;
}

/**
 * 只在后台给了 model_prev（换过模型）时返回；第一次见到模型、模型名或时刻缺失时返回 null，整句不渲染。
 */
export function modelChangeView(lead: LeadData, now?: TimeInput): ModelChangeView | null {
  const prev = (lead.model_prev ?? '').trim();
  const model = (lead.model ?? '').trim();
  const since = clock(lead.model_since, now);
  if (prev === '' || model === '' || !since) return null;
  return { since, model };
}

/**
 * 宽屏页头名字下面那一行（#1645）：「领队空闲 · N 项进行中（…）」，领队工作中时写「领队工作中」，
 * 没有进行中的工单时写「没有进行中的工单」。与手机页头、领队列表同一函数（model/progress 的 doingLine）。
 */
export function benchStateText(project: Project): string {
  return doingLine(project);
}

export interface LeadMonitorSummaryView {
  level: LeadMonitorLevel;
  tone: StatusTone;
  mark: string;
  badge: string;
  reason: string;
  dispatchPaused: boolean;
  mergePaused: boolean;
  inspectStatus: LeadInspectStatus;
  checkedAt: string | null;
  lastInspectAt: string | null;
  inspectSummary: string | null;
  inspectReasons: string[];
  draftNudge: string | null;
}

const MONITOR_META: Record<LeadMonitorLevel, { tone: StatusTone; mark: string; badge: string }> = {
  red: { tone: 'red', mark: '●', badge: '需介入' },
  amber: { tone: 'amber', mark: '▲', badge: '预警' },
  normal: { tone: 'green', mark: '✓', badge: '正常' },
};

/** 读取领队监控与异构巡检视图；老快照未附带 monitor 字段时返回 null。 */
export function leadMonitorView(lead: Lead | null | undefined): LeadMonitorSummaryView | null {
  const mon = getLeadHealth(lead)?.monitor;
  if (!mon) return null;
  const meta = MONITOR_META[mon.level];
  const primary = mon.reasons.find((r) => r.level === mon.level) ?? mon.reasons[0];
  let reason = primary?.message.trim() ?? '';
  if (!reason && mon.level !== 'normal') {
    reason = (mon.inspect_summary ?? '').trim();
  }
  if (!reason && mon.dispatch_paused) {
    reason = mon.merge_paused ? '已暂停派单与自动合并' : '已暂停派单';
  }
  return {
    level: mon.level,
    tone: meta.tone,
    mark: meta.mark,
    badge: meta.badge,
    reason,
    dispatchPaused: mon.dispatch_paused,
    mergePaused: mon.merge_paused,
    inspectStatus: mon.inspect_status,
    checkedAt: mon.checked_at || null,
    lastInspectAt: mon.last_inspect_at ?? null,
    inspectSummary: mon.inspect_summary ?? null,
    inspectReasons: mon.inspect_reasons ?? [],
    draftNudge: mon.draft_nudge ?? null,
  };
}
