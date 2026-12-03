/**
 * 项目页「你交代的事」的纯数据加工：分组、时间文字、进度文字、标题与原话。
 * 只读看板给的 requests，不发请求、不碰 DOM，方便单元测试。
 * 依据：旧页面 static/js/owner-requests.js（BASE 8a4b47e）的分组与文案，以及第三版设计。
 * 不变式：没有类型断言（as const 除外）。
 */

import type { Project, Requests } from '../../../api/types';
import { clock } from '../../../model/time';

export type RequestsView = NonNullable<Requests>;
export type ReqRow = RequestsView['rows'][number];
export type ReqIssue = ReqRow['issue_facts'][number];

export const DAY_MS = 24 * 3600 * 1000;
/** 盒子进度的上限：超过这个张数改用细进度条 */
export const BOX_LIMIT = 12;
/**
 * 每段展开时最多露几条（规范「清单四层」：展开的段超出时其余收进「其余 N 项 ▸」；#1563、#1656）。
 * 项目页的需求块和工单进度块用同一个数，整页三屏以内看完。
 */
export const SEG_LIMIT = 2;

/** 显示用的分组。done 与 recent 由时间决定，其余一一对应看板的 group。 */
export type ReqGroupId = 'mine' | 'doing' | 'queued' | 'unplanned' | 'awaiting' | 'recent' | 'done' | 'declined' | 'handed';

export interface ReqGroup {
  id: ReqGroupId;
  title: string;
  /** 默认折叠成一行（更早完成、不做） */
  folded: boolean;
  rows: ReqRow[];
}

/** 解析时间，不合法返回 null */
export function parseTime(iso: string | null | undefined): Date | null {
  if (!iso) return null;
  const t = Date.parse(iso);
  return Number.isNaN(t) ? null : new Date(t);
}

/** 时刻：当天只写 HH:MM，同一年跨天写「M月D日 HH:MM」，跨年加年份 */
export function whenText(iso: string | null | undefined, now: number): string {
  return clock(iso, now);
}

/** 标题行：领队 HH:MM 更新；上一任领队写的换成「可能已过时」 */
export function stampText(req: RequestsView, now: number): string {
  if (!req.mine) return '这份记录由上一任领队填写，可能已过时';
  const when = whenText(req.updated_at, now);
  return when ? `领队 ${when} 更新` : '领队更新时间未知';
}

/** 「N 项未完成」：未完成不含已完成、不做、待领队确认 */
export function unfinishedRows(rows: ReqRow[]): ReqRow[] {
  return rows.filter((r) => ['waiting_owner', 'doing', 'queued', 'unplanned'].includes(r.group));
}

export function awaitingRows(rows: ReqRow[]): ReqRow[] {
  return rows.filter((r) => r.group === 'awaiting_lead');
}

/** 按时间从新到旧：做完的按做完的时间，其余按交代的时间 */
function sortAt(r: ReqRow): number {
  const iso = r.group === 'done' && r.updated_at ? r.updated_at : r.said_at;
  return parseTime(iso)?.getTime() ?? 0;
}

function groupIdOf(r: ReqRow, now: number): ReqGroupId {
  switch (r.group) {
    case 'waiting_owner':
      return 'mine';
    case 'doing':
      return 'doing';
    case 'queued':
      return 'queued';
    case 'unplanned':
      return 'unplanned';
    case 'awaiting_lead':
      return 'awaiting';
    case 'declined':
      return 'declined';
    case 'handed_off':
      return 'handed';
    default: {
      // 做完的：24 小时内进「最近完成」，更早的进「更早完成」
      const at = parseTime(r.updated_at);
      return at && now - at.getTime() <= DAY_MS ? 'recent' : 'done';
    }
  }
}

const GROUP_TITLES: Record<ReqGroupId, string> = {
  mine: '待办',
  doing: '进行中',
  queued: '排队中',
  unplanned: '未安排',
  awaiting: '待领队确认',
  recent: '最近完成',
  done: '更早完成',
  declined: '不做',
  handed: '已转给别的项目',
};

const GROUP_ORDER: ReqGroupId[] = ['mine', 'doing', 'queued', 'unplanned', 'awaiting', 'recent', 'done', 'declined', 'handed'];
const FOLDED: ReqGroupId[] = ['done', 'declined', 'handed'];

/** 分组，顺序固定；没有行的组不返回。组内按时间从新到旧。 */
export function groupRows(rows: ReqRow[], now: number): ReqGroup[] {
  const buckets = new Map<ReqGroupId, ReqRow[]>();
  for (const r of rows) {
    const id = groupIdOf(r, now);
    buckets.set(id, [...(buckets.get(id) ?? []), r]);
  }
  return GROUP_ORDER.flatMap((id) => {
    const list = buckets.get(id);
    if (!list || list.length === 0) return [];
    return [{ id, title: GROUP_TITLES[id], folded: FOLDED.includes(id), rows: [...list].sort((a, b) => sortAt(b) - sortAt(a)) }];
  });
}

/** 标题：看板或领队给的原样用；只有原话时加「」引用，并标记为弱化 */
export function quoteSaid(said: string | null | undefined): string {
  const s = String(said ?? '').trim();
  return s.length > 24 ? `「${s.slice(0, 24)}…」` : `「${s}」`;
}

export function rowTitle(r: ReqRow): { text: string; fallback: boolean } {
  const shown = r.shown_title.trim();
  if (r.shown_title_from === 'lead' && shown) return { text: shown, fallback: false }; // copy-ok: 数据来源字段值
  if (shown) return { text: shown.startsWith('「') ? shown : quoteSaid(shown), fallback: true };
  return { text: quoteSaid(r.said), fallback: true };
}

/** 发给领队的「跟进」里用的标题：去掉外层「」，免得套成两层 */
export function followUpTitle(r: ReqRow): string {
  const { text } = rowTitle(r);
  return text.replace(/^「([\s\S]*)」$/, '$1');
}

export function followUpText(r: ReqRow, words: string): string {
  return `关于我交代的事「${followUpTitle(r)}」：${words}`;
}

/** 行的时间：做完写完成时刻，其余写交代时刻 */
export function rowTime(r: ReqRow, now: number): string {
  const finished = r.state === 'done';
  const iso = finished && r.updated_at ? r.updated_at : r.said_at;
  const when = whenText(iso, now) || '时间未知';
  return `${when} ${finished && r.updated_at ? '完成' : '交代'}`;
}

/** 进度：没有工单写「未建工单」；有工单写盒子数和文字 */
export interface ProgressView {
  noIssue: boolean;
  total: number;
  done: number;
  boxes: ('done' | 'half' | 'empty')[] | null;
  barPercent: number;
  text: string;
}

export function boxKind(f: ReqIssue): 'done' | 'half' | 'empty' {
  if (f.state === 'closed') return 'done';
  if (f.state === 'open' && (f.stage || f.workers.length > 0)) return 'half';
  return 'empty';
}

export function issueProgressText(f: ReqIssue): string {
  return f.progress || f.stage || (f.state === 'closed' ? '已关闭' : f.state === 'open' ? '未关闭' : '看板没有这项工单的数据');
}

export function progressOf(r: ReqRow): ProgressView {
  const facts = r.issue_facts;
  if (facts.length === 0) {
    return { noIssue: true, total: 0, done: 0, boxes: null, barPercent: 0, text: '未建工单' };
  }
  const total = r.issue_summary?.total ?? facts.length;
  const done = r.issue_summary?.closed ?? facts.filter((f) => f.state === 'closed').length;
  const rest = facts.filter((f) => f.state !== 'closed');
  const restText = rest.length > 0 ? ` · 其余 ${total - done} 项，${[...new Set(rest.map(issueProgressText))].join('；')}` : '';
  return {
    noIssue: false,
    total,
    done,
    boxes: facts.length <= BOX_LIMIT ? facts.map(boxKind) : null,
    barPercent: total > 0 ? Math.round((100 * done) / total) : 0,
    text: `${total} 项工单 · 已完成 ${done}${restText}`,
  };
}

/** 没有下一步、但相关的单已经全部做完：看板说的那一句 */
export function nextLine(r: ReqRow): { kind: 'next' | 'gap' | 'none'; text: string } {
  if (r.next) return { kind: 'next', text: `下一步：${r.next}` };
  if (r.gap) return { kind: 'gap', text: r.gap };
  return { kind: 'none', text: '' };
}

/** 读不懂要明说：读不懂前有记录的显示那一份，并说从什么时候起读不懂 */
export function errorLine(req: RequestsView, now: number): string {
  if (!req.error) return '';
  if (req.stale) {
    const since = whenText(req.error_since, now);
    const sincePart = since ? `自 ${since} 起` : '';
    return `领队的记录${sincePart}无法解析（${req.error}）；以下为 ${whenText(req.updated_at, now) || '时间未知'} 的版本`;
  }
  return `领队的记录无法解析：${req.error}`;
}

/** 没有记录文件（present 为假）时的一句 */
export function absentLine(req: RequestsView | null): string {
  return req && req.present ? '' : '领队还没开始记需求'; // copy-ok: 验收判据原文
}

export function awaitingCount(req: RequestsView): number {
  return awaitingRows(req.rows).length;
}

/** 项目页上的标题计数：「6 项未完成」，有待领队确认的再加「· 2 项待领队确认」 */
export function countText(req: RequestsView): string {
  const live = unfinishedRows(req.rows).length;
  const awaiting = awaitingCount(req);
  return `${live} 项未完成${awaiting ? ` · ${awaiting} 项待领队确认` : ''}`;
}

/** 从项目里取出 requests；没有就是 null */
export function requestsOf(project: Project | null | undefined): RequestsView | null {
  return project?.requests ?? null;
}

/** 发跟进的目标窗格：看板给的 lead_pane，没有就用领队的窗格 */
export function leadPaneOf(project: Project, req: RequestsView): string | null {
  return req.lead_pane || project.lead?.pane || null;
}

/** 行上能不能跟进：没做完的才有，领队没有窗口时不显示 */
export function canFollowUp(group: ReqGroupId, pane: string | null): boolean {
  return Boolean(pane) && !['recent', 'done', 'declined', 'handed'].includes(group);
}

/** 行的 group 对应的显示组（给详情和行共用） */
export function groupOfRow(r: ReqRow, now: number): ReqGroupId {
  return groupIdOf(r, now);
}
