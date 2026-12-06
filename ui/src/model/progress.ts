// ui/src/model/progress.ts: 状态判断纯函数模块
export interface Role { word?: string | null; kind?: string | null; }
export interface Agent {
  name: string; pane?: string | null; worker?: boolean | null; worker_issue?: number | null;
  role?: Role | null; status?: string | null; anomaly?: string | null; waiting_background?: number | null;
  quota?: Record<string, unknown> | null; activity?: { said?: string | null; what?: string | null } | null;
  brief?: string | null; title?: string | null; for_seconds?: number | null; model?: string | null;
}
export interface Pr { state?: string | null; number?: number | null; ci?: string | null; }
export interface RowItem {
  type?: string | null; number?: number | null; title?: string | null; issue_state?: string | null;
  prs?: Pr[] | null; status?: string | null; anomaly?: string | null; anomaly_kind?: string | null;
}
export interface IssueFact { number?: number | null; title?: string | null; state?: string | null; }
export interface RequestRow {
  id: string; group?: string | null; state?: string | null; said?: string | null;
  said_at?: string | null; updated_at?: string | null; shown_title?: string | null;
  shown_now?: string | null; waiting_issue?: number | null; issues?: number[] | null;
  issue_facts?: IssueFact[] | null; handed_to?: string | null;
}
export interface RequestsData { present?: boolean | null; error?: string | null; stale?: boolean | null; rows?: RequestRow[] | null; }
export type LeadMonitorLevel = 'normal' | 'amber' | 'red';
export type LeadInspectStatus = 'idle' | 'running' | 'done' | 'failed';
export interface LeadMonitorReason {
  key: string;
  level: LeadMonitorLevel;
  message: string;
  detail?: Record<string, unknown> | null;
  fingerprint?: string | null;
}
export interface LeadMonitor {
  level?: LeadMonitorLevel | null;
  reasons?: LeadMonitorReason[] | null;
  dispatch_paused?: boolean | null;
  merge_paused?: boolean | null;
  inspect_status?: LeadInspectStatus | null;
  checked_at?: string | null;
  last_inspect_at?: string | null;
  inspect_summary?: string | null;
  inspect_reasons?: string[] | null;
  draft_nudge?: string | null;
}
export interface LeadHealth {
  problems?: string[] | null;
  notice?: string | null;
  auto_notify?: { kind?: string | null; state?: string | null; at?: number | null }[] | null;
  monitor?: LeadMonitor | null;
}
export interface LeadAgent extends Agent { open_asks?: number | null; needs_you?: boolean | null; decide?: boolean | null; health?: LeadHealth | null; }
export interface Project {
  id: string; lead?: LeadAgent | null; all_agents?: Agent[] | null; rows?: RowItem[] | null; requests?: RequestsData | null;
  glance?: { relay_steps?: Record<string, string> | null } | null;
}
export interface Board { projects?: Project[] | null; }
export const ROLE_DOING: Record<string, string> = { 实现: '实现中', 评审: '评审中', 计划评审: '评审中', 评判: '评审中', 修复: '修复中', 测试: '编写测试中', 合并: '合并中', 计划: '设计中', 调研: '调研中', 取证: '取证中' };
export const PLACES = ['工作中', '等待评审', '等待修复', '等待测试', '等待实现', '等待合并', '等待 CI', '接力运行中', '等待领队处理', '状态未知', '已完成，待关闭', '空闲'] as const;
export type WorkerBucket = typeof PLACES[number];
export const WAIT_FOR_ROLE: Record<string, WorkerBucket> = { 评审: '等待评审', 计划评审: '等待评审', 评判: '等待评审', 修复: '等待修复', 测试: '等待测试', 实现: '等待实现', 合并: '等待合并' };
export const SEGMENTS = [{ key: 'mine', name: '待办' }, { key: 'doing', name: '进行中' }, { key: 'queued', name: '排队中' }, { key: 'stalled', name: '暂无工人' }, { key: 'unplanned', name: '未安排' }, { key: 'confirm', name: '待领队确认' }, { key: 'done', name: '已完成' }] as const;

export const AWAITING_LEAD = 'awaiting_lead';
export const num = (v: unknown): number => Math.max(0, Math.floor(Number(v) || 0));
export const awaitingLead = (r: RequestRow | null | undefined): boolean => r?.group === AWAITING_LEAD;
export const roleWord = (a: Agent | null | undefined): string => a?.role?.word || '工人';
export const workers = (p: Project | null | undefined): Agent[] =>
  (p?.all_agents || []).filter((a): a is Agent => Boolean(a && a.pane && a.name !== p?.lead?.name));
export const waitsBackground = (a: Agent | null | undefined): boolean =>
  num(a?.waiting_background) > 0 && (a?.status === 'done' || a?.status === 'idle') && !a?.quota;
export const isWorking = (a: Agent | null | undefined): boolean =>
  Boolean(a && ((a.status === 'working' && !a.anomaly && !a.quota) || waitsBackground(a)));
export const stepOf = (a: Agent | null | undefined): string => {
  if (waitsBackground(a)) return `等待后台任务（${num(a?.waiting_background)} 个）`;
  const act = a?.activity;
  return String(act?.said || act?.what || a?.brief || a?.title || '');
};
export const rowOf = (p: Project | null | undefined, n: number): RowItem | null =>
  (p?.rows || []).find(r => Boolean(r && r.type === 'item' && r.number === n)) || null;
export const factOf = (p: Project | null | undefined, n: number): IssueFact | null => {
  for (const r of p?.requests?.rows || []) {
    const f = (r.issue_facts || []).find(x => x && x.number === n);
    if (f) return f;
  }
  return null;
};
export const prs = (row: RowItem | null | undefined): Pr[] => (Array.isArray(row?.prs) ? row.prs : []);
export const openPr = (row: RowItem | null | undefined): Pr | null => prs(row).find(x => x.state === 'OPEN') || null;
export const mergedPr = (row: RowItem | null | undefined): Pr | null => prs(row).find(x => x.state === 'MERGED') || null;
export function issueState(p: Project | null | undefined, n: number): 'open' | 'closed' | null {
  const row = rowOf(p, n);
  if (row?.issue_state === 'OPEN') return 'open';
  if (row?.issue_state === 'CLOSED') return 'closed';
  const f = factOf(p, n);
  if (f?.state === 'open' || f?.state === 'closed') return f.state;
  return null;
}
export const closedAndMerged = (p: Project | null | undefined, n: number): boolean => issueState(p, n) === 'closed' && Boolean(mergedPr(rowOf(p, n)));
export const issueTitle = (p: Project | null | undefined, n: number): string => factOf(p, n)?.title || rowOf(p, n)?.title || '';
export const doersOf = (p: Project | null | undefined, n: number): Agent[] => workers(p).filter(a => a.worker_issue === n && isWorking(a)).sort((x, y) => num(x.for_seconds) - num(y.for_seconds));
function relayStepOf(p: Project | null | undefined, n: number): string | null {
  const steps = p?.glance?.relay_steps;
  if (!steps || typeof steps !== 'object') return null;
  const key = String(n);
  if (!Object.prototype.hasOwnProperty.call(steps, key)) return null;
  const step = steps[key];
  if (typeof step !== 'string') return null;
  const trimmed = step.trim();
  return trimmed && trimmed !== 'woken' ? step : null;
}
export interface IssueStepDoer { name: string; role: string; stage: string; step: string; forSeconds: number; }
export interface IssueStepResult {
  n: number; title: string; doers: IssueStepDoer[]; live: boolean; unknown: boolean;
  pr: number | null; stage: string; holder: string | null;
}
export function issueStep(p: Project | null | undefined, n: number): IssueStepResult {
  const doers: IssueStepDoer[] = doersOf(p, n).map(a => ({
    name: a.name, role: roleWord(a), stage: ROLE_DOING[roleWord(a)] || '工作中',
    step: stepOf(a), forSeconds: num(a.for_seconds),
  }));
  const row = rowOf(p, n);
  const basePr: number | null = null;
  const base = { n, title: issueTitle(p, n), doers, live: doers.length > 0, unknown: false, pr: basePr };
  const first = doers[0];
  if (first) return { ...base, stage: first.stage, holder: first.name };
  const state = issueState(p, n);
  if (state === 'closed') {
    const merged = mergedPr(row);
    return { ...base, stage: merged ? '已合并' : '已关闭', holder: null, pr: merged ? (merged.number ?? null) : null };
  }
  if (state === null) return { ...base, stage: '状态未知', holder: null, unknown: true };
  const pr = openPr(row);
  const relayStep = relayStepOf(p, n);
  if (relayStep) return { ...base, stage: '接力运行中', holder: '接力', pr: pr?.number ?? null };
  if (pr) {
    if (pr.ci === 'pending') return { ...base, stage: '等待 CI', holder: 'CI', pr: pr.number ?? null };
    if (pr.ci === 'fail') return { ...base, stage: 'CI 未通过', holder: '领队', pr: pr.number ?? null };
    const reviewed = workers(p).some(a => a.worker_issue === n && WAIT_FOR_ROLE[roleWord(a)] === '等待评审');
    return { ...base, stage: reviewed ? '等待合并' : '等待评审', holder: '领队', pr: pr.number ?? null };
  }
  const someone = workers(p).some(a => a.worker_issue === n);
  return { ...base, stage: someone ? '等待领队处理' : '未派工', holder: '领队' };
}
export interface WhereaboutsResult { bucket: WorkerBucket; why: string; }
export function whereabouts(p: Project | null | undefined, a: Agent): WhereaboutsResult {
  if (isWorking(a)) return { bucket: '工作中', why: stepOf(a) };
  if (a.anomaly) return { bucket: '等待领队处理', why: String(a.anomaly) };
  if (a.quota) return { bucket: '等待领队处理', why: '额度受阻' };
  if (a.status === 'blocked') return { bucket: '等待领队处理', why: '等待按键或选择' };
  const n = a.worker_issue;
  if (n != null) {
    const state = issueState(p, n);
    if (state === 'closed') return { bucket: '已完成，待关闭', why: `#${n} 已关闭` };
    if (state === null) return { bucket: '状态未知', why: `#${n} 状态未知` };
    const other = doersOf(p, n).find(x => x !== a);
    if (other) {
      const w = roleWord(other);
      return { bucket: WAIT_FOR_ROLE[w] ?? '等待领队处理', why: `${other.name} ${ROLE_DOING[w] || '工作中'}` };
    }
    const relayStep = relayStepOf(p, n);
    if (relayStep) return { bucket: '接力运行中', why: `接力 · ${relayStep}` };
    const pr = openPr(rowOf(p, n));
    if (pr?.ci === 'pending') return { bucket: '等待 CI', why: `PR #${pr.number} 检查中` };
    if (pr?.ci === 'fail') return { bucket: '等待领队处理', why: `PR #${pr.number} CI 未通过` };
    if (pr) return { bucket: '等待领队处理', why: `PR #${pr.number} 待合并` };
    return { bucket: '等待领队处理', why: `#${n} 未关闭，无人接手` };
  }
  return a.status === 'idle' ? { bucket: '空闲', why: String(a.brief || '') } : { bucket: '已完成，待关闭', why: '没有对应的工单' };
}
export interface WorkerPlaceRow { a: Agent; bucket: WorkerBucket; why: string; }
export interface WorkerGroup { bucket: WorkerBucket; rows: WorkerPlaceRow[]; }
export interface WorkerPlacesResult { list: WorkerPlaceRow[]; groups: WorkerGroup[]; doing: WorkerPlaceRow[]; }
export function workerPlaces(p: Project | null | undefined): WorkerPlacesResult {
  const list = workers(p).map(a => ({ a, ...whereabouts(p, a) }));
  const groups: WorkerGroup[] = [];
  for (const bucket of PLACES) {
    const rows = list.filter(x => x.bucket === bucket);
    if (rows.length > 0) {
      rows.sort((x, y) => num(x.a.for_seconds) - num(y.a.for_seconds));
      groups.push({ bucket, rows });
    }
  }
  return { list, groups, doing: list.filter(x => x.bucket === '工作中') };
}
const saidAt = (x: { r?: RequestRow | null }): number => Date.parse(String(x.r?.said_at || '')) || 0;
function stalledWhy(facts: IssueFact[], steps: IssueStepResult[]): string {
  if (!facts.length) return '未建工单';
  const open = steps.filter(s => !['已合并', '已关闭'].includes(s.stage));
  if (!open.length) return `相关 ${facts.length} 项工单均已完成，领队未结项`; // copy-ok: 验收判据原文
  const known = open.filter(s => !s.unknown);
  if (!known.length) return '相关工单状态未知';
  return known.map(s => `#${s.n} ${s.stage}`).join('；');
}
export interface RequestItemDoer extends IssueStepDoer { n: number; }
export interface RequestSegmentItem { id: string; title: string; now: string; r?: RequestRow; steps: IssueStepResult[]; doers: RequestItemDoer[]; after?: { n: number; title: string } | null; why?: string; }
export interface DirectRequestItem { id: string; n: number; direct: boolean; note: string; title: string; steps: IssueStepResult[]; doers: RequestItemDoer[]; }
export interface RequestsResult {
  present: boolean; error: string | null; stale: boolean;
  segments: {
    mine: RequestSegmentItem[]; doing: RequestSegmentItem[]; queued: RequestSegmentItem[];
    stalled: RequestSegmentItem[]; unplanned: RequestSegmentItem[]; confirm: RequestSegmentItem[];
    done: RequestSegmentItem[];
  };
  direct: DirectRequestItem[]; open: number;
}
export function requests(p: Project | null | undefined): RequestsResult {
  const req = p?.requests;
  const segments: RequestsResult['segments'] = { mine: [], doing: [], queued: [], stalled: [], unplanned: [], confirm: [], done: [] };
  const out: RequestsResult = { present: Boolean(req?.present), error: req?.error || null, stale: Boolean(req?.stale), segments, direct: [], open: 0 };
  const rows = out.present ? (req?.rows || []) : [];
  for (const r of rows) {
    const g = r.group || r.state;
    const facts = r.issue_facts || [];
    const steps = facts.flatMap(f => (typeof f?.number === 'number' ? [issueStep(p, f.number)] : []));
    const doers = steps.flatMap(s => s.doers.map(d => ({ n: s.n, ...d })));
    const item: RequestSegmentItem = {
      id: r.id, title: r.shown_title || r.said || '', now: r.shown_now || (g === 'handed_off' && r.handed_to ? `已转给 ${r.handed_to} 领队` : ''), r, steps, doers,
    };
    if (g === 'done' || g === 'declined' || g === 'handed_off') segments.done.push(item);
    else if (awaitingLead(r)) segments.confirm.push(item);
    else if (g === 'waiting_owner') segments.mine.push(item);
    else if (g === 'unplanned') segments.unplanned.push(item);
    else if (g === 'queued') {
      const n = r.waiting_issue;
      item.after = n != null ? { n, title: issueTitle(p, n) } : null;
      segments.queued.push(item);
    } else if (doers.length > 0) {
      segments.doing.push(item);
    } else {
      item.why = stalledWhy(facts, steps);
      segments.stalled.push(item);
    }
  }
  segments.mine.sort((a, b) => saidAt(a) - saidAt(b));
  segments.doing.sort((a, b) => Math.min(...a.doers.map(d => d.forSeconds)) - Math.min(...b.doers.map(d => d.forSeconds)) || saidAt(b) - saidAt(a));
  segments.queued.sort((a, b) => saidAt(a) - saidAt(b));
  segments.stalled.sort((a, b) => saidAt(b) - saidAt(a));
  segments.unplanned.sort((a, b) => saidAt(a) - saidAt(b));
  segments.confirm.sort((a, b) => saidAt(b) - saidAt(a));
  segments.done.sort((a, b) => (Date.parse(String(b.r?.updated_at || '')) || 0) - (Date.parse(String(a.r?.updated_at || '')) || 0));
  if (out.present) {
    const linked = new Set(rows.flatMap(r => (r.issue_facts || []).map(f => f?.number)));
    for (const r of rows) for (const n of r.issues || []) linked.add(n);
    const seen = new Set<number>();
    for (const a of workers(p)) {
      const n = a.worker_issue;
      if (n == null || linked.has(n) || seen.has(n) || !isWorking(a)) continue;
      seen.add(n);
      const step = issueStep(p, n);
      out.direct.push({
        id: `#${n}`, n, direct: true, note: '领队直接派出，不在需求里',
        title: step.title || String(a.brief || `#${n}`), steps: [step], doers: step.doers.map(d => ({ n, ...d })),
      });
    }
  }
  out.open = segments.mine.length + segments.doing.length + segments.queued.length + segments.stalled.length + segments.unplanned.length;
  return out;
}
const PROBLEM_KINDS: readonly [string, string][] = [['看守', 'watchdog'], ['接力', 'relays'], ['交接文件', 'handoff']] as const;
const READ_FAILED = /读(?:不|取失败)|无法读取/;
export interface AnomalyEntry { project: string; kind: string; text: string; basis: string; n?: number | null; title?: string; by?: string | null; notifiedAt?: number | null; }
export interface AnomaliesResult { open: AnomalyEntry[]; handling: AnomalyEntry[]; longTerm: AnomalyEntry[]; unknown: AnomalyEntry[]; }
export function anomalies(p: Project | null | undefined): AnomaliesResult {
  const out: AnomaliesResult = { open: [], handling: [], longTerm: [], unknown: [] };
  if (!p) return out;
  const project = p.id;
  const hasLead = Boolean(p.lead);
  const put = (entry: AnomalyEntry, by?: string | null) => {
    if (!hasLead) out.longTerm.push(entry);
    else if (by) out.handling.push({ ...entry, by });
    else out.open.push(entry);
  };
  if (hasLead && p.lead) {
    const notices = Array.isArray(p.lead.health?.auto_notify) ? p.lead.health.auto_notify : [];
    const problems = Array.isArray(p.lead.health?.problems) ? p.lead.health.problems : [];
    for (const text of problems) {
      const t = String(text);
      if (READ_FAILED.test(t)) {
        out.unknown.push({ project, kind: 'problem', text: t, basis: `领队状况：${t}` });
        continue;
      }
      const matched = PROBLEM_KINDS.find(([prefix]) => t.startsWith(prefix));
      const sent = matched ? notices.find(x => x && x.kind === matched[1] && x.state === 'sent') : null;
      put({ project, kind: 'problem', text: t, basis: `领队状况：${t}`, notifiedAt: sent ? (sent.at ?? null) : null }, sent ? '已自动通知领队' : null);
    }
    if (p.lead.anomaly) put({ project, kind: 'leadRow', text: `领队 ${String(p.lead.anomaly)}`, basis: `领队窗格：${String(p.lead.anomaly)}` }, null);
    // 领队额度受阻：契约里领队的 quota 有值即一处（旧页面 core.js quotaWord；#1492 起与左栏、列表同一份）。
    // 后台在领队自己那一行也写 anomaly（anomaly_kind: 'quota'），那一条已算，所以只在没有 anomaly 时才补，避免一处算成两处
    if (p.lead.quota && !p.lead.anomaly) put({ project, kind: 'quota', text: '领队额度受阻', basis: '领队额度有值（看板领队记录）' }, null);
  }
  const seen = new Set<number>();
  for (const r of p.rows || []) {
    if (!r || r.type !== 'item' || !r.anomaly || r.status === 'done') continue;
    const n = r.number;
    if (n != null && (seen.has(n) || closedAndMerged(p, n))) continue;
    if (n != null) seen.add(n);
    const doer = n != null ? doersOf(p, n)[0] : null;
    const text = n != null ? `#${n} ${r.anomaly}` : String(r.anomaly);
    const pr = r.anomaly_kind === 'ci_failed' ? openPr(r) : null;
    const basis = pr ? `PR #${pr.number} 的检查结果为未通过（看板工单记录）` : `看板工单记录：${r.anomaly}`;
    put({ project, kind: 'row', n, text, title: r.title || '', basis }, doer ? `${doer.name} 正在处理` : null);
  }
  for (const a of workers(p)) {
    // 卡住或异常的工人，以及额度受阻的工人，各算一处（额度受阻的工人同样算：B-part-counts-124）
    if (!a.anomaly && a.status !== 'stuck' && !a.quota) continue;
    const n = a.worker_issue;
    if (n != null && (seen.has(n) || issueState(p, n) === 'closed')) continue;
    if (n != null) seen.add(n);
    const other = n != null ? doersOf(p, n).find(x => x !== a) : null;
    const detail = a.anomaly ? String(a.anomaly) : a.quota ? '额度受阻' : '卡住';
    put(
      { project, kind: 'worker', n: n ?? null, text: `${a.name} ${detail}`, basis: `工人窗格 ${a.name}：${detail}` },
      other ? `${other.name} 正在处理` : null,
    );
  }
  return out;
}
export const projectsOf = (board: Board | null | undefined): Project[] => (board?.projects || []).filter(Boolean);
export interface RailWordOptions { questions?: (p: Project) => number; }
export function questionsOf(p: Project | null | undefined, opts: RailWordOptions = {}): number {
  if (p && typeof opts.questions === 'function') return num(opts.questions(p));
  const asks = num(p?.lead?.open_asks);
  return asks || (p?.lead?.status === 'blocked' ? 1 : 0);
}
export const doingCount = (p: Project | null | undefined): number => workers(p).filter(isWorking).length;
const DOING_EXCLUDED = new Set(['已合并', '已关闭', '未派工', '状态未知']);
function addProjectDoing(p: Project | null | undefined, counts: Map<string, number>): number {
  if (!p) return 0;
  const issues = new Set<number>();
  for (const r of p.rows || []) {
    if (r && r.type === 'item' && typeof r.number === 'number' && Number.isFinite(r.number)) issues.add(r.number);
  }
  for (const a of workers(p)) {
    if (typeof a.worker_issue === 'number' && Number.isFinite(a.worker_issue)) issues.add(a.worker_issue);
  }
  let total = 0;
  for (const n of issues) {
    const raw = issueStep(p, n).stage;
    if (DOING_EXCLUDED.has(raw)) continue;
    const stage = raw === '等待 CI' ? '等待测试' : raw;
    counts.set(stage, (counts.get(stage) ?? 0) + 1);
    total += 1;
  }
  return total;
}
/** 单项目或多项目进行中的工单汇总：「N 项进行中（…）」，没有进行中的工单时返回 null */
export function doingText(projects: Project | null | undefined | readonly (Project | null | undefined)[]): string | null {
  const list = Array.isArray(projects) ? projects : [projects];
  const counts = new Map<string, number>();
  let total = 0;
  for (const p of list) total += addProjectDoing(p, counts);
  if (total === 0) return null;
  const top = [...counts.entries()].sort((a, b) => b[1] - a[1]).slice(0, 2).map(([s, c]) => `${c} 项${s}`).join('，');
  return `${total} 项进行中（${top}）`;
}
/** 汇总单项目或多项目进行中的工单：「N 项进行中（…）」，没有时写「没有进行中的工单」 */
export function doingSummary(projects: Project | null | undefined | readonly (Project | null | undefined)[]): string {
  return doingText(projects) ?? '没有进行中的工单';
}
/** 按项目生成状态行：「领队工作中 / 领队空闲 · N 项进行中（…）」 */
export function doingLine(p: Project | null | undefined): string {
  const self = p?.lead?.status === 'working' ? '领队工作中' : '领队空闲';
  return `${self} · ${doingSummary(p)}`;
}
export const leadsOf = (board: Board | null | undefined): Project[] => projectsOf(board).filter(p => Boolean(p.lead));
export const Progress = { ROLE_DOING, PLACES, SEGMENTS, AWAITING_LEAD, awaitingLead, workers, isWorking, rowOf, issueState, issueStep, whereabouts, workerPlaces, requests, anomalies, questionsOf, doingText, doingSummary, doingLine, leadsOf };
export default Progress;
