/**
 * 工单页的纯数据逻辑：筛选、计数、排序、分组、问领队的目标。
 *
 * 依据：docs/design/issues.md；旧实现 BASE 8a4b47e 的 static/js/issues.js 与 lead-desk.js 的 askLeadAboutIssue。
 * 不引用别的画面，不碰 DOM。不变式：没有类型断言（as const 除外）。
 */

import type { ApiIssues } from '../../api/gen/endpoints/issues';

export type IssueRecord = ApiIssues['issues'][number];
export type Progress = IssueRecord['progress'];

export const PROGRESS_ORDER: readonly Progress[] = ['decide', 'working', 'pr', 'nobody', 'closed'];

export const PROGRESS_WORD: Record<Progress, string> = {
  decide: '待你决定',
  working: '进行中',
  pr: '已开 PR',
  nobody: '未开始',
  closed: '已关闭',
};

/** 行上的记号（静态字符；进行中的 ✻ 由样式转动） */
export const ROW_MARK: Record<Progress, string> = {
  decide: '●',
  working: '✻',
  pr: '○',
  nobody: '□',
  closed: '✓',
};

/** 分组标题上的记号 */
export const GROUP_MARK: Record<Progress, string> = {
  decide: '●',
  working: '✻',
  pr: '○',
  nobody: '○',
  closed: '–',
};

/** 默认展开的分组；未开始与已关闭折成一行，筛选选中它们时直接展开 */
export const DEFAULT_OPEN: Record<Progress, boolean> = {
  decide: true,
  working: true,
  pr: true,
  nobody: false,
  closed: false,
};

export const NO_LABEL = '（无标签）';

export const LABEL_GROUPS = ['状态', '风险', '类型', '范围', '其他'] as const;
export type LabelGroup = (typeof LABEL_GROUPS)[number];

/** 默认就显示的标签组；其余三组要点「更多标签」才显示（除非其中有选中项） */
export const ALWAYS_LABEL_GROUPS: readonly LabelGroup[] = ['状态', '风险'];

const STATUS_LABELS: ReadonlySet<string> = new Set([
  'ready-for-agent',
  'ready-for-human',
  'needs-triage',
  'needs-info',
  'deferred',
  'hold',
  'blocked',
  'needs-spec',
  'tracking',
  'idea',
  'wontfix',
]);

export function labelGroupOf(label: string): LabelGroup {
  if (label === NO_LABEL) return '其他';
  if (STATUS_LABELS.has(label)) return '状态';
  if (label.startsWith('risk:')) return '风险';
  if (label.startsWith('type:')) return '类型';
  if (label.startsWith('area:')) return '范围';
  return '其他';
}

export interface IssueFilters {
  /** false：未关闭；true：近 7 天关闭（接口给的是已关闭工单） */
  closed: boolean;
  progress: Progress[];
  projects: string[];
  labels: string[];
  q: string;
}

export const EMPTY_FILTERS: IssueFilters = {
  closed: false,
  progress: [],
  projects: [],
  labels: [],
  q: '',
};

export function isClosedIssue(issue: IssueRecord): boolean {
  return issue.state !== 'OPEN';
}

export function labelsOf(issue: IssueRecord): string[] {
  return issue.labels.length > 0 ? issue.labels : [NO_LABEL];
}

export type FacetSkip = 'progress' | 'projects' | 'labels';

/** 是否通过筛选；skip 指定跳过哪一组条件，用来算「选了这一项以外」时各选项的数量 */
export function matchesFilters(
  issue: IssueRecord,
  filters: IssueFilters,
  skip?: FacetSkip,
): boolean {
  if (skip !== 'progress' && filters.progress.length > 0) {
    if (!filters.progress.includes(issue.progress)) return false;
  }
  if (skip !== 'projects' && filters.projects.length > 0) {
    if (!filters.projects.includes(issue.ws ?? '')) return false;
  }
  if (skip !== 'labels' && filters.labels.length > 0) {
    const labels = labelsOf(issue);
    if (!labels.some((l) => filters.labels.includes(l))) return false;
  }
  const q = filters.q.trim().toLowerCase();
  if (!q) return true;
  const haystack = [issue.title, issue.title_src, `#${issue.number}`, issue.project ?? '']
    .map((t) => (t ?? '').toLowerCase());
  return haystack.some((t) => t.includes(q));
}

/** 当前视图（未关闭或近 7 天关闭）下的全部工单，不含其他筛选 */
export function viewIssues(issues: readonly IssueRecord[], closed: boolean): IssueRecord[] {
  return issues.filter((i) => isClosedIssue(i) === closed);
}

export function progressCounts(
  base: readonly IssueRecord[],
  filters: IssueFilters,
): Record<Progress, number> {
  const counts: Record<Progress, number> = { decide: 0, working: 0, pr: 0, nobody: 0, closed: 0 };
  for (const i of base) {
    if (matchesFilters(i, filters, 'progress')) counts[i.progress] += 1;
  }
  return counts;
}

export interface ProjectOption {
  ws: string;
  label: string;
  count: number;
}

/**
 * 项目选项：包含左栏里每个项目（没有工单、没有领队的也要有），按工单数降序，同数按名称升序。
 * boardProjects 只用来补全名称和没有工单的项目。
 */
export function projectOptions(
  base: readonly IssueRecord[],
  filters: IssueFilters,
  boardProjects: readonly { id: string; label: string; name: string }[],
): ProjectOption[] {
  const labels = new Map<string, string>();
  for (const i of base) {
    const ws = i.ws ?? '';
    if (!labels.has(ws)) labels.set(ws, i.project || ws);
  }
  for (const p of boardProjects) {
    if (!labels.has(p.id)) labels.set(p.id, p.name || p.label || p.id);
  }
  for (const ws of filters.projects) {
    if (!labels.has(ws)) labels.set(ws, ws);
  }
  const counts = new Map<string, number>();
  for (const i of base) {
    if (!matchesFilters(i, filters, 'projects')) continue;
    const ws = i.ws ?? '';
    counts.set(ws, (counts.get(ws) ?? 0) + 1);
  }
  return [...labels.entries()]
    .map(([ws, label]) => ({ ws, label, count: counts.get(ws) ?? 0 }))
    .sort((a, b) => b.count - a.count || a.label.localeCompare(b.label));
}

export interface LabelOption {
  label: string;
  count: number;
  selected: boolean;
}

export interface LabelGroupOptions {
  group: LabelGroup;
  items: LabelOption[];
}

/** 标签选项：数量为 0 且未选中的不显示；每组按标签名升序 */
export function labelOptions(
  base: readonly IssueRecord[],
  filters: IssueFilters,
): LabelGroupOptions[] {
  const counts = new Map<string, number>();
  for (const i of base) {
    if (!matchesFilters(i, filters, 'labels')) continue;
    for (const l of labelsOf(i)) counts.set(l, (counts.get(l) ?? 0) + 1);
  }
  const names = new Set<string>([...counts.keys(), ...filters.labels]);
  const byGroup = new Map<LabelGroup, LabelOption[]>();
  for (const label of names) {
    const selected = filters.labels.includes(label);
    const count = counts.get(label) ?? 0;
    if (count === 0 && !selected) continue;
    const group = labelGroupOf(label);
    const list = byGroup.get(group) ?? [];
    list.push({ label, count, selected });
    byGroup.set(group, list);
  }
  const result: LabelGroupOptions[] = [];
  for (const group of LABEL_GROUPS) {
    const items = (byGroup.get(group) ?? []).sort((a, b) => a.label.localeCompare(b.label));
    if (items.length > 0) result.push({ group, items });
  }
  return result;
}

/** 列表里要显示的工单：按进度排序，同进度按最近更新（秒数小的在前）排序 */
export function listIssues(issues: readonly IssueRecord[], filters: IssueFilters): IssueRecord[] {
  const rank = new Map<Progress, number>(PROGRESS_ORDER.map((p, idx) => [p, idx]));
  const base = viewIssues(issues, filters.closed);
  return base
    .filter((i) => matchesFilters(i, filters))
    .sort((a, b) => {
      const byRank = (rank.get(a.progress) ?? 0) - (rank.get(b.progress) ?? 0);
      if (byRank !== 0) return byRank;
      return (a.updated_ago ?? Number.MAX_SAFE_INTEGER) - (b.updated_ago ?? Number.MAX_SAFE_INTEGER);
    });
}

export function filtersActive(filters: IssueFilters): boolean {
  return filters.progress.length > 0 || filters.projects.length > 0 || filters.labels.length > 0 || filters.q.trim() !== '';
}

export interface ProjectLike {
  id: string;
  lead?: {
    pane?: string | null;
    question?: string | null;
    dialog?: { question: string } | null;
  } | null;
}

export interface LeadAskTarget {
  ws: string;
  pane: string;
  question: string;
}

/**
 * 找一张单在领队那边的未回答提问：问题文字与单上的「要你决定」一致才算。
 * 优先找单所在的项目。找不到返回 null。
 */
export function leadAskFor(issue: IssueRecord, projects: readonly ProjectLike[]): LeadAskTarget | null {
  const question = (issue.ask ?? '').trim();
  if (!question) return null;
  const preferred = [issue.task_ws, issue.ws].filter((w): w is string => Boolean(w));
  const ordered = [
    ...preferred
      .map((id) => projects.find((p) => p.id === id))
      .filter((p): p is ProjectLike => Boolean(p)),
    ...projects.filter((p) => !preferred.includes(p.id)),
  ];
  for (const project of ordered) {
    const lead = project.lead;
    if (!lead) continue;
    const texts = [lead.question, lead.dialog?.question].map((t) => (t ?? '').trim());
    if (texts.includes(question)) {
      return { ws: project.id, pane: lead.pane ?? '', question };
    }
  }
  return null;
}

/** 「问领队」时预填到领队输入框的草稿（不发送） */
export function askLeadDraft(issue: IssueRecord): string {
  const title = (issue.title || issue.title_src || '').trim();
  return `关于 #${issue.number}「${title}」：现在要我决定什么？请用选择题问我。`;
}

/** 旧地址 #issues/<工作区>/<进度> 里的进度名：项目页清单的「进行中」分组链接写的是 doing，工单页里叫 working */
const LEGACY_PROGRESS: Readonly<Record<string, Progress>> = { doing: 'working' };

/**
 * 从 hash 读出工单筛选：#issues?p=wA&progress=decide,working&q=x；
 * 旧地址 #issues/<工作区>/<进度> 也认。未知的值一律忽略。
 */
export function filtersFromHash(hash: string): IssueFilters {
  const raw = hash.startsWith('#') ? hash.slice(1) : hash;
  const qIndex = raw.indexOf('?');
  const path = qIndex >= 0 ? raw.slice(0, qIndex) : raw;
  const sp = new URLSearchParams(qIndex >= 0 ? raw.slice(qIndex + 1) : '');
  const segments = path.split('/').filter(Boolean);
  const legacyWs = segments[0] === 'issues' ? segments[1] : undefined;
  const legacyProgress = segments[0] === 'issues' ? segments[2] : undefined;
  const progress = (sp.get('progress') ?? (legacyProgress ? (LEGACY_PROGRESS[legacyProgress] ?? legacyProgress) : ''))
    .split(',')
    .filter((p): p is Progress => PROGRESS_ORDER.some((k) => k === p));
  const project = sp.get('p') ?? legacyWs ?? '';
  const labels = (sp.get('labels') ?? '').split(',').filter(Boolean);
  return {
    closed: sp.get('closed') === '1',
    progress,
    projects: project ? [project] : [],
    labels,
    q: sp.get('q') ?? '',
  };
}

/** 把筛选写回 hash 的 query，与 filtersFromHash 互逆（只写用到的键） */
export function hashFromFilters(filters: IssueFilters): string {
  const sp = new URLSearchParams();
  if (filters.closed) sp.set('closed', '1');
  if (filters.progress.length > 0) sp.set('progress', filters.progress.join(','));
  const project = filters.projects[0];
  if (project) sp.set('p', project);
  if (filters.labels.length > 0) sp.set('labels', filters.labels.join(','));
  if (filters.q) sp.set('q', filters.q);
  const query = sp.toString();
  return query ? `#issues?${query}` : '#issues';
}
