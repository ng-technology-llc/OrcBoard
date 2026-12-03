/**
 * 项目页页头要显示的几句话：副标题、领队一行、看守程序一行和它有没有问题、GitHub 数据新旧。纯函数，不碰页面。
 * 不变式：没有类型断言（as const 除外）。
 */

import type { Board, Project } from '../../api/types';
import { countProjectAsking } from '../../model/asks';
import { Progress } from '../../model/progress';
import { ago, clock } from '../../model/time';
import { formatDuration } from '../../parts/words/duration';
import { boolField, isRecord, numField } from './fields';

export interface Subtitle {
  text: string;
  /** you：要你决定（朱红）；ink：墨色 */
  tone: 'you' | 'ink';
}

export function subtitleOf(project: Project): Subtitle {
  const lead = project.lead;
  // 「待你决定」与左栏、待你决定页同一口径：领队还没答的问题卡（#1571）。不看领队的 needs_you 标志，它可能亮着而没有题
  if (countProjectAsking(project) > 0) return { text: '待你决定', tone: 'you' };
  if (lead && lead.status === 'done' && typeof lead.label === 'string' && lead.label.includes('已回复')) {
    return { text: 'lead 已回复，请查看', tone: 'ink' }; // copy-ok: 验收判据原文
  }
  const done = project.done ?? 0;
  const total = project.total ?? 0;
  // 状态句只说状态，不按已关单的比例写「即将完成」「已过半」（#442）；工单全关了，看还有没有工人在做
  if (total > 0 && done >= total) {
    return { text: Progress.workers(project).some(Progress.isWorking) ? '工人工作中' : '全部完成', tone: 'ink' };
  }
  return { text: '推进中', tone: 'ink' };
}

/** 领队等你定的那件事（report.waiting_on_owner）：没有结构化的题时写在页头；有题就由题列着 */
export function decisionTextOf(project: Project): string | null {
  const report = project.lead?.report;
  if (!report || (Array.isArray(report.asks) && report.asks.length > 0)) return null;
  const text = report.waiting_on_owner;
  return typeof text === 'string' && text.trim() !== '' ? text.trim() : null;
}

export interface LeadLineView {
  name: string;
  /** 状态词，带记号：「● 等待回复 · 3 分钟」「▲ 额度用完 · 15:00 恢复」 */
  state: string;
  tone: 'you' | 'warn' | 'ink';
  model: string | null;
  inferred: boolean;
}

function waitedText(seconds: number | null): string {
  if (seconds === null || seconds < 60) return '';
  return ` · ${formatDuration(seconds)}`;
}

/** 领队推断等待时效：近期（5 分钟 / 300 秒内）的推断视为正在等待，超出该时间视作陈旧记录 */
export const RECENT_INFERRED_SECONDS = 300;

/**
 * 领队等你多久：按领队还没答的提问里最近的那一条自己的时刻算（领队停在「等回复」这个状态，是从最近一次提问开始的），写法与首页、待你决定同一个（parts/words/duration.ts）。
 * 没有带时刻的提问时返回 null，调用方退回领队窗格的计时。
 */
function latestOpenAskWait(project: Project, nowMs: number): string | null {
  const asks = project.lead?.report?.asks;
  if (!Array.isArray(asks)) return null;
  let newest: number | null = null;
  for (const ask of asks) {
    if (!isRecord(ask) || boolField(ask, 'answered') || boolField(ask, 'dismissed')) continue;
    const from = ask.from_at;
    const at = typeof from === 'string' ? Date.parse(from) : NaN;
    if (Number.isFinite(at) && (newest === null || at > newest)) newest = at;
  }
  if (newest === null) return null;
  return formatDuration(Math.max(0, Math.floor((nowMs - newest) / 1000)));
}

export function leadLineOf(project: Project, nowMs: number = Date.now()): LeadLineView | null {
  const lead = project.lead;
  if (!lead) return null;
  const name = lead.name || '领队';
  const model = typeof lead.model === 'string' && lead.model.length > 0 ? lead.model : null;
  const inferred =
    (typeof lead.label === 'string' && lead.label.includes('看板推断')) ||
    (typeof project.inferred_seconds === 'number' &&
      project.inferred_seconds >= 0 &&
      project.inferred_seconds <= RECENT_INFERRED_SECONDS);
  const forSeconds = typeof lead.for_seconds === 'number' ? lead.for_seconds : null;
  if (lead.anomaly_kind === 'quota' && lead.anomaly) {
    return { name, state: `▲ ${lead.anomaly}`, tone: 'warn', model, inferred };
  }
  if (lead.needs_you) {
    const label = lead.label || '等待回复';
    // 这一行说的是领队在这个状态里待了多久（lead.for_seconds 的语义在这里是对的），写法与全站一致
    const asked = latestOpenAskWait(project, nowMs);
    const waited = asked !== null ? ` · ${asked}` : waitedText(forSeconds);
    return { name, state: `● ${label}${waited}`, tone: 'you', model, inferred: false };
  }
  if (lead.status === 'working') return { name, state: '✻ 工作中', tone: 'ink', model, inferred: false };
  if (lead.status === 'done' && typeof lead.label === 'string' && lead.label.includes('已回复')) {
    return { name, state: lead.label, tone: 'ink', model, inferred: false };
  }
  if (inferred) {
    return { name, state: '看板推断：可能在等你', tone: 'ink', model, inferred: true }; // copy-ok: 验收判据原文
  }
  return { name, state: lead.label || '– 空闲', tone: 'ink', model, inferred: false };
}

export function watchdogLineOf(project: Project, now: number): string | null {
  if (!project.lead) return null;
  const wd = project.watchdog;
  if (!wd) return null;
  const last = wd.last_scan_at ? new Date(wd.last_scan_at) : null;
  const lastValid = last && !Number.isNaN(last.getTime()) ? last : null;
  if (wd.state === 'running') return '看守程序：运行中';
  if (wd.state === 'reported') {
    const minutes = lastValid ? Math.max(0, Math.floor((now - lastValid.getTime()) / 60000)) : 0;
    return `看守程序：已报告问题，等待领队处理（${minutes} 分钟）`;
  }
  if (wd.state === 'stopped') {
    // 没有在途工作时看守停着是正常的，不提示
    if (!wd.has_live_work) return null;
    return lastValid
      ? `看守程序：未运行，上次巡查 ${clock(lastValid, now)}`
      : '看守程序：未运行，没有巡查记录';
  }
  return null;
}

/**
 * 看守程序有没有问题：已报告问题、或有在途工作却停着。页头状态句后面带一个 ▲，细节收在「项目信息 ▸」里（#1655）。
 * 运行中、没有在途工作时停着都不算问题，和 watchdogLineOf 的琥珀色同一个口径。
 */
export function watchdogTroubleOf(project: Project, now: number): string | null {
  const line = watchdogLineOf(project, now);
  if (!line || project.watchdog?.state === 'running') return null;
  return line;
}

/** 两个领队抢一个项目时看板只认一个：提示整句，后台给数组或单句都接 */
export function conflictNoticeOf(project: Project): string | null {
  const raw: unknown = project.lead_conflict;
  if (typeof raw === 'string' && raw.length > 0) return raw;
  if (Array.isArray(raw)) {
    const first: unknown = raw[0];
    if (typeof first === 'string' && first.length > 0) return raw.filter((r): r is string => typeof r === 'string').join('；');
  }
  return null;
}

export interface GithubView {
  repo: string;
  url: string;
  fresh: string;
  stale: boolean;
}

export function githubViewOf(project: Project, board: Board | null | undefined, nowMs: number): GithubView | null {
  const repo = project.repo;
  if (!repo) return null;
  const checked: unknown = board?.github?.checked;
  const entry: unknown = isRecord(checked) ? checked[repo] : null;
  const checkedAt = isRecord(entry) ? numField(entry, 'checked_at') : null;
  const stale = isRecord(entry) && boolField(entry, 'stale');
  const age = checkedAt === null ? '' : ago(checkedAt * 1000, nowMs);
  let fresh = '';
  if (age === '刚刚') fresh = stale ? '暂时无法获取 GitHub 数据，显示的是刚刚的数据' : '刚刚更新';
  else if (age) fresh = stale ? `暂时无法获取 GitHub 数据，显示的是 ${age}的数据` : `${age}更新`;
  return { repo, url: `https://github.com/${repo}`, fresh, stale };
}
