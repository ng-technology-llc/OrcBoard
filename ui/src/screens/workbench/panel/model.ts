/**
 * 「工人和需求」面板（#1642）的纯函数：分段、段名上的数、领队状况里的几行。不碰 DOM，不引用 React。
 * 数字只经 model/counts 取（和手机页签上的数同一处，B-part-counts-020），本文件不自己数。
 * 不变式：除 as const 外没有类型断言。
 */

import type { Project } from '../../../api/types';
import { getLeadHealth, getLeadNotice, isWorkspaceNameShown } from '../../../api/guards';
import { computeProjectCounts, countProjectUnhandled } from '../../../model/counts';
import { modelLabel } from '../../../model/modelLabel';
import { clock } from '../../../model/time';
import { leadMeta, modelChangeView } from '../header/view';

/** 面板的三段，先后就是分段控件上的左右 */
export const PANEL_SEGMENTS = ['requests', 'workers', 'lead'] as const; // copy-ok: 段的标识，不是界面文字

export type PanelSegment = (typeof PANEL_SEGMENTS)[number];

/** 段名（分段控件上的字，后面可能再带一个数） */
export const SEGMENT_NAMES: Readonly<Record<PanelSegment, string>> = {
  requests: '需求',
  workers: '工人',
  lead: '领队',
};

/** 按段名找段（`openLeadPanel(page, '工人')` 这类按字找的地方用）；认不出返回 null */
export function segmentOfName(name: string): PanelSegment | null {
  for (const seg of PANEL_SEGMENTS) {
    if (SEGMENT_NAMES[seg] === name) return seg;
  }
  return null;
}

/**
 * 分段控件上的字：「需求 7」「工人 12」「领队」。
 * 需求的数是没做完的需求（和手机「需求」页签同一个数），工人的数是「共 M 个」的 M；数为 0 时只写段名。
 */
export function segmentLabels(project: Project | null | undefined): Record<PanelSegment, string> {
  const counts = project ? computeProjectCounts(project) : null;
  const withCount = (name: string, n: number): string => (n > 0 ? `${name} ${n}` : name);
  return {
    requests: withCount(SEGMENT_NAMES.requests, counts?.unfinished ?? 0),
    workers: withCount(SEGMENT_NAMES.workers, counts?.totalWorkers ?? 0),
    lead: SEGMENT_NAMES.lead,
  };
}

/**
 * 看守程序一行，写法和项目页页头的那一行一样（画面之间不互相引用，这里照写一份）。
 * 没有看守的数据、或看守停着但没有在途工作（停着是正常的）时返回 null，不列这一行。
 */
export function watchdogText(project: Project | null | undefined, now: number): string | null {
  const wd = project?.watchdog;
  if (!project?.lead || !wd) return null;
  const last = wd.last_scan_at ? new Date(wd.last_scan_at) : null;
  const lastValid = last && !Number.isNaN(last.getTime()) ? last : null;
  if (wd.state === 'running') return '运行中';
  if (wd.state === 'reported') {
    const minutes = lastValid ? Math.max(0, Math.floor((now - lastValid.getTime()) / 60000)) : 0;
    return `已报告问题，等待领队处理（${minutes} 分钟）`;
  }
  if (wd.state === 'stopped') {
    if (!wd.has_live_work) return null;
    return lastValid ? `未运行，上次巡查 ${clock(lastValid, now)}` : '未运行，没有巡查记录';
  }
  return null;
}

/**
 * 要留意的情况（原手机页签下那行提示，旧页面 lead-page.js 的 leadAttnText 三条，#699）：看守程序没在跑（或报了问题）、
 * 上下文用过八成、有无人处理的异常（open 档，同 model/counts 的 countProjectUnhandled）。
 * 手机聊天页把它收成「工人和需求」圆按钮上的 ▲，句子放在面板「领队」段最上面（#1646）。都没有时返回空数组。
 */
export function leadAttention(project: Project | null | undefined): string[] {
  if (!project) return [];
  const parts: string[] = [];
  const wd = project.watchdog;
  if (wd?.state === 'reported') parts.push('看守程序报告问题');
  else if (wd?.state === 'stopped') parts.push('看守程序未运行');
  const context = typeof project.lead?.context === 'number' ? project.lead.context : 0;
  if (context > 80) parts.push(`上下文已用 ${context}%`);
  const anomalies = countProjectUnhandled(project);
  if (anomalies > 0) parts.push(`${anomalies} 处异常`);
  const mon = getLeadHealth(project.lead)?.monitor;
  if (mon && mon.level !== 'normal') {
    const primary = mon.reasons.find((r) => r.level === mon.level) ?? mon.reasons[0];
    const msg = primary?.message.trim() || (mon.inspect_summary ?? '').trim();
    parts.push(msg || (mon.level === 'red' ? '监控需介入' : '监控预警'));
  }
  return parts;
}

/** 领队状况的一行：左边是名目，右边是值；值是后台给的字符串，画的时候经 parts/Text */
export interface LeadStatusRow {
  key: 'model' | 'context' | 'tab' | 'workspace' | 'watchdog' | 'notice';
  label: string;
  value: string;
}

/**
 * 领队状况（「领队」段）：模型和换模型时刻、上下文 N%、终端页签名、工作区、看守程序、领队的提示。
 * 模型名经 model/modelLabel 换成全站同一个显示名（#1666）。
 * 没有数据的那一行不列；一行都没有时返回空数组。
 */
export function leadStatusRows(project: Project | null | undefined, now: number): LeadStatusRow[] {
  const lead = project?.lead;
  if (!project || !lead) return [];
  const rows: LeadStatusRow[] = [];
  const change = modelChangeView(lead, now);
  const since = clock(lead.model_since, now);
  if (change) {
    rows.push({ key: 'model', label: '模型', value: `${modelLabel(change.model)}（${change.since} 起改用）` });
  } else if (lead.model) {
    const name = modelLabel(lead.model);
    rows.push({ key: 'model', label: '模型', value: since ? `${name}（${since} 起使用）` : name });
  }
  const meta = leadMeta(lead);
  if (meta.context !== null || meta.contextUsed !== null) {
    const parts = [meta.context !== null ? `${meta.context}%` : null, meta.contextUsed].filter((x): x is string => x !== null);
    rows.push({ key: 'context', label: '上下文', value: parts.join(' · ') });
  }
  const tab = (lead.tab_label ?? '').trim();
  if (tab !== '') rows.push({ key: 'tab', label: '终端页签', value: tab });
  if (isWorkspaceNameShown(project) && project.label) {
    rows.push({ key: 'workspace', label: '工作区', value: project.label });
  }
  const watchdog = watchdogText(project, now);
  if (watchdog) rows.push({ key: 'watchdog', label: '看守程序', value: watchdog });
  const notice = getLeadNotice(lead);
  if (notice) rows.push({ key: 'notice', label: '提示', value: notice });
  return rows;
}
