/**
 * 存储清理画面的纯逻辑：回包整形、分区、文字、选中项。
 *
 * 可清与否只看后端给的 cleanable，前端不自己判断；「无法自动判断」的分组只看后端给的 cause。
 * 不变式：没有类型断言（as const 除外）；不引用 React。
 */

import { clock } from '../../model/time';

export interface ResItem {
  id: string;
  group: string;
  object: string;
  project: string;
  name: string;
  status: string;
  issue: string;
  cwd: string;
  pane: string;
  size: string;
  stalled: boolean;
  reason: string;
  cleanable: string;
  cause: string;
  idle: string;
  close: string;
  branch: string;
  title: string;
  commits: string[];
  ignored: string[];
  onBranch: boolean | null;
  /** 点下去做什么，后端（resources_text.py）给的原句；没给时是空串，页面不自己拼 */
  does: string;
  /** 怎么找回，后端给的原句；没给时是空串 */
  recover: string;
}

export interface CleanId {
  id: string;
  name: string;
}

export interface CleanResult {
  id: string;
  name: string;
  ok: boolean;
  message: string;
}

export interface CleanInfo {
  startedAt: number;
  step: string;
  finishedAt: number | null;
  ids: CleanId[];
  results: CleanResult[];
  current: string;
  stopped: boolean;
  /** 清理记录文件（clean.jsonl）的绝对路径；后台没给时是空串，页面不自己拼 */
  logPath: string;
}

export interface Unchecked {
  line: string;
  reason: string;
}

/** 一项自动清理过的结果（auto_clean.recent 的一行，clean.jsonl 里 trigger 为 auto 的结果行） */
export interface AutoCleanEntry {
  /** clean.jsonl 的 time，ISO 8601 原样 */
  at: string;
  id: string;
  name: string;
  object: string;
  ok: boolean;
  /** 做了什么，后端原句；没给时是空串 */
  does: string;
  /** 怎么找回，后端原句；没给时是空串 */
  recover: string;
  message: string;
}

/** 快照的 auto_clean（#2025）：看板在后台检查后自己清理确定安全的项 */
export interface AutoClean {
  enabled: boolean;
  /** 暂停的原因，没有暂停时为 null */
  pausedReason: string | null;
  intervalSeconds: number | null;
  lastRunAt: number | null;
  nextRunAt: number | null;
  /** 最近 7 天自动清理过的逐项，照后端的倒序 */
  recent: AutoCleanEntry[];
  neverTouches: string;
  logPath: string;
}

export interface ResData {
  state: string;
  checkedAt: number | null;
  checkId: string;
  items: ResItem[];
  unchecked: Unchecked[];
  error: string;
  usedCount: number | null;
  clean: CleanInfo | null;
  /** 后台没给（从没检查过、旧后台）时为 null，页面不自己补 */
  autoClean: AutoClean | null;
  /** 待你决定的项数，后端只算一次；后台没给时为 null，页面不自己数 */
  decideCount: number | null;
}

export function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null && !Array.isArray(v);
}

function str(v: unknown): string {
  return typeof v === 'string' ? v : '';
}

function num(v: unknown): number | null {
  return typeof v === 'number' && Number.isFinite(v) ? v : null;
}

function strList(v: unknown): string[] {
  return Array.isArray(v) ? v.filter((x): x is string => typeof x === 'string') : [];
}

function recList(v: unknown): Record<string, unknown>[] {
  return Array.isArray(v) ? v.filter(isRecord) : [];
}

function parseItem(raw: Record<string, unknown>): ResItem {
  return {
    id: str(raw.id),
    group: str(raw.group),
    object: str(raw.object),
    project: str(raw.project),
    name: str(raw.name),
    status: str(raw.status),
    issue: str(raw.issue),
    cwd: str(raw.cwd),
    pane: str(raw.pane),
    size: str(raw.size),
    stalled: raw.stalled === true,
    reason: str(raw.reason),
    cleanable: str(raw.cleanable),
    cause: str(raw.cause),
    idle: str(raw.idle),
    close: str(raw.close),
    branch: str(raw.branch),
    title: str(raw.title),
    commits: strList(raw.commits),
    ignored: strList(raw.ignored),
    onBranch: typeof raw.on_branch === 'boolean' ? raw.on_branch : null,
    does: str(raw.does),
    recover: str(raw.recover),
  };
}

function parseClean(raw: unknown): CleanInfo | null {
  if (!isRecord(raw)) return null;
  const current = raw.current;
  return {
    startedAt: num(raw.started_at) ?? 0,
    step: str(raw.step),
    finishedAt: num(raw.finished_at),
    ids: recList(raw.ids).map((r) => ({ id: str(r.id), name: str(r.name) })),
    results: recList(raw.results).map((r) => ({
      id: str(r.id),
      name: str(r.name),
      ok: r.ok === true,
      message: str(r.message),
    })),
    current: typeof current === 'string' ? current : isRecord(current) ? str(current.id) : '',
    stopped: raw.stopped === true,
    logPath: str(raw.log_path),
  };
}

function parseAutoClean(raw: unknown): AutoClean | null {
  if (!isRecord(raw)) return null;
  const paused = raw.paused_reason;
  return {
    enabled: raw.enabled === true,
    pausedReason: typeof paused === 'string' && paused !== '' ? paused : null,
    intervalSeconds: num(raw.interval_seconds),
    lastRunAt: num(raw.last_run_at),
    nextRunAt: num(raw.next_run_at),
    recent: recList(raw.recent).map((r) => ({
      at: str(r.at),
      id: str(r.id),
      name: str(r.name),
      object: str(r.object),
      ok: r.ok === true,
      does: str(r.does),
      recover: str(r.recover),
      message: str(r.message),
    })),
    neverTouches: str(raw.never_touches),
    logPath: str(raw.log_path),
  };
}

/** 回包（未知形状）整形成页面用的形状 */
export function parseResources(raw: unknown): ResData | null {
  if (!isRecord(raw)) return null;
  return {
    state: str(raw.state) || 'idle',
    checkedAt: num(raw.checked_at),
    checkId: str(raw.check_id),
    items: recList(raw.items).map(parseItem),
    unchecked: recList(raw.unchecked).map((r) => ({ line: str(r.line), reason: str(r.reason) })),
    error: str(raw.error),
    usedCount: num(raw.used_count),
    clean: parseClean(raw.clean),
    autoClean: parseAutoClean(raw.auto_clean),
    decideCount: num(raw.decide_count),
  };
}

export interface Cause {
  key: string;
  name: string;
  loss: string;
}

/** 四组的顺序、组名和「会失去什么」 */
export const CAUSES: readonly Cause[] = [
  { key: 'files', name: '有未提交的文件', loss: '清理会删除这些未提交的文件' },
  { key: 'branch', name: '分支未合并', loss: '清理会删除未合并的提交' },
  { key: 'window', name: '窗口仍开着', loss: '关闭会丢失窗口里的终端内容' },
  { key: 'idle', name: '长期未使用', loss: '清理后需要时可重新创建' },
] as const;

export function causeOf(item: ResItem): string {
  return CAUSES.some((c) => c.key === item.cause) ? item.cause : 'idle';
}

export interface Parts {
  used: ResItem[];
  stalled: ResItem[];
  auto: ResItem[];
  choose: ResItem[];
  keep: ResItem[];
}

export function splitItems(items: readonly ResItem[]): Parts {
  const parts: Parts = { used: [], stalled: [], auto: [], choose: [], keep: [] };
  for (const item of items) {
    if (item.stalled) parts.stalled.push(item);
    else if (item.group === 'in_use' || item.group === 'in-use') parts.used.push(item);
    else if (item.cleanable === 'auto') parts.auto.push(item);
    else if (item.cleanable === 'choose') parts.choose.push(item);
    else parts.keep.push(item);
  }
  return parts;
}

export function chooseByCause(choose: readonly ResItem[], key: string): ResItem[] {
  return choose.filter((item) => causeOf(item) === key);
}

/** 可勾选的项，按页面上从上到下的顺序：只有待你决定的四组（可直接清理的项交给看板自己清，#2026） */
export function selectable(parts: Parts): ResItem[] {
  const out: ResItem[] = [];
  for (const c of CAUSES) out.push(...chooseByCause(parts.choose, c.key));
  return out;
}

export function usedCount(data: ResData, parts: Parts): number {
  return data.usedCount ?? parts.used.length;
}

export function waitedText(startedAt: number, nowMs: number): string {
  const sec = Math.max(0, Math.floor(nowMs / 1000 - startedAt));
  const m = Math.floor(sec / 60);
  return m ? `${m} 分 ${sec % 60} 秒` : `${sec % 60} 秒`;
}

/** 后端的「未处理：原因」「已停止，未处理」只留原因 */
export function whyNot(message: string): string {
  const why = message.replace(/^未处理：/, '').replace(/，?未处理$/, '');
  return why || '原因不明';
}

export function isStopped(r: CleanResult): boolean {
  return !r.ok && r.message.startsWith('已停止');
}

/**
 * 已清理的项下面那句找回说明（docs/design/resources-panel.md「结果写在行上」）。
 * 路径只照后台清理结果给的 log_path，页面不自己拼；后台没给时返回空串，那一行不显示（#1225）。
 */
export function recoverNote(logPath: string): string {
  const path = logPath.trim();
  if (path === '') return '';
  return `已记入清理记录（${path}）。要找回，联系这一项所属项目的领队`;
}

const UNITS: Record<string, number> = { B: 1, K: 1024, M: 1024 ** 2, G: 1024 ** 3, T: 1024 ** 4 };

function bytesOf(size: string): number | null {
  const m = size.trim().match(/^(\d+(?:\.\d+)?)\s*([BKMGT])i?B?$/i);
  const unit = m?.[2];
  const amount = m?.[1];
  if (unit === undefined || amount === undefined) return null;
  return Number(amount) * (UNITS[unit.toUpperCase()] ?? 1);
}

/** 「约 1.9G」：把各项的 size 加起来；没有大小的项不计，另外说明 */
export function sizeText(items: readonly ResItem[]): string {
  let total = 0;
  let unknown = 0;
  for (const item of items) {
    const bytes = bytesOf(item.size);
    if (bytes === null) unknown += 1;
    else total += bytes;
  }
  if (items.length === 0 || unknown === items.length) return '';
  let unit = 'B';
  for (const u of ['K', 'M', 'G', 'T']) if (total >= (UNITS[u] ?? Infinity)) unit = u;
  const n = total / (UNITS[unit] ?? 1);
  const shown = n >= 10 || unit === 'B' ? String(Math.round(n)) : String(Math.round(n * 10) / 10);
  return `约 ${shown}${unit}${unknown ? `，另有 ${unknown} 项大小不明` : ''}`;
}

const BULK_KINDS: ReadonlyArray<readonly [string, (n: number) => string]> = [
  ['terminal', (n) => `关闭 ${n} 个空终端窗格，屏幕上的输出不保留`],
  ['worker', (n) => `关闭 ${n} 个工人窗口，不删目录`],
  ['process', (n) => `结束 ${n} 个遗留进程`],
  ['container', (n) => `停止并删除 ${n} 个容器，容器里的数据找不回`],
  ['worktree-registration', (n) => `删除 ${n} 条目录已不存在的 git 登记，不动任何文件`],
] as const;

const AUTO_KINDS: ReadonlyArray<readonly [string, (n: number) => string]> = [
  ['worktree', (n) => `删除 ${n} 个工作目录，看板不删分支`],
  ['terminal', (n) => `关闭 ${n} 个空终端窗格，不删目录`],
  ['worker', (n) => `关闭 ${n} 个工人窗口，不删目录`],
  ['process', (n) => `结束 ${n} 个遗留进程`],
  ['container', (n) => `停止并删除 ${n} 个容器`],
  ['worktree-registration', (n) => `删除 ${n} 条目录已不存在的 git 登记，不动任何文件`],
] as const;

/** 原来「可直接清理」那一区的标题（#2026）：没有暂停时等看板自己清；暂停时写没有清，不写「等待」 */
export function autoTitle(count: number, pausedReason: string | null): string {
  return pausedReason ? `自动清理已暂停 · ${count} 项没有清` : `等待自动清理 ${count} 项`;
}

/** 后台检查的间隔：整小时写「每 N 小时」，否则写分钟 */
export function intervalText(seconds: number): string {
  if (seconds >= 3600 && seconds % 3600 === 0) return `每 ${seconds / 3600} 小时`;
  return `每 ${Math.max(1, Math.round(seconds / 60))} 分钟`;
}

export interface AutoRound {
  /** 这一轮第一项（最晚的一项）的时间，秒；读不出时间时为 null */
  at: number | null;
  entries: AutoCleanEntry[];
}

/** clean.jsonl 的 ISO 时间换成秒；读不出时为 null */
export function entryEpoch(entry: AutoCleanEntry): number | null {
  const ms = Date.parse(entry.at);
  return Number.isFinite(ms) ? Math.floor(ms / 1000) : null;
}

/**
 * 把最近自动清理过的逐项（后端已按时间倒序）分成一轮一轮：相邻两项隔了半个后台间隔以上就是另一轮。
 * 顺序照后端给的，不重排。
 */
export function autoRounds(recent: readonly AutoCleanEntry[], intervalSeconds: number | null): AutoRound[] {
  const gap = Math.max(600, (intervalSeconds ?? 7200) / 2);
  const rounds: AutoRound[] = [];
  let prev: number | null = null;
  for (const entry of recent) {
    const at = entryEpoch(entry);
    const last = rounds[rounds.length - 1];
    if (last && (at === null || prev === null || prev - at < gap)) last.entries.push(entry);
    else rounds.push({ at, entries: [entry] });
    if (at !== null) prev = at;
  }
  return rounds;
}

/** 一轮的时间（同一天 HH:MM，同一年跨天 M月D日 HH:MM，跨年加年份） */
export function roundWhen(epochSeconds: number, nowMs: number): string {
  return clock(epochSeconds, nowMs);
}

/** 「可直接清理」区的说明：按区里实际有的种类分句写，没有的种类不提；怎么找回写在各行下面。为什么可清写在各行的原因里 */
export function autoNote(auto: readonly ResItem[]): string {
  const parts: string[] = [];
  for (const [kind, say] of AUTO_KINDS) {
    const n = auto.filter((item) => item.object === kind).length;
    if (n) parts.push(say(n));
  }
  return parts.length ? `${parts.join('；')}。怎么找回写在各行下面` : '';
}

/** 批量确认：全是工作目录时写删哪几个、约多大、看板不删分支；混有其他种类时按种类分句 */
export function bulkText(auto: readonly ResItem[]): { text: string; yes: string } {
  const dirs = auto.filter((item) => item.object === 'worktree');
  const size = sizeText(dirs);
  if (dirs.length === auto.length) {
    return {
      text: `将删除下面 ${auto.length} 个工作目录${size ? `，${size}` : ''}；看板不删分支，每一项怎么找回写在那一行下面`,
      yes: `确认清理这 ${auto.length} 个工作目录`,
    };
  }
  const parts = dirs.length ? [`删除 ${dirs.length} 个工作目录${size ? `（${size}）` : ''}，看板不删分支`] : [];
  for (const [kind, say] of BULK_KINDS) {
    const n = auto.filter((item) => item.object === kind).length;
    if (n) parts.push(say(n));
  }
  return { text: `将清理下面 ${auto.length} 项：${parts.join('；')}`, yes: `确认清理这 ${auto.length} 项` };
}

/** 勾选后的确认：逐组写数量和会失去什么 */
export function pickText(picked: readonly ResItem[]): string {
  const lines: string[] = [];
  const autoN = picked.filter((item) => item.cleanable === 'auto').length;
  if (autoN) lines.push(`可直接清理 ${autoN} 项（怎么找回写在各行下面）`);
  for (const c of CAUSES) {
    const n = picked.filter((item) => item.cleanable === 'choose' && causeOf(item) === c.key).length;
    if (n) lines.push(`${c.name} ${n} 项（${c.loss}）`);
  }
  return `清理选中的 ${picked.length} 项：${lines.join('；')}。`;
}

/** 一项行内的操作按钮名：目录和目录登记「清理」，窗口「关闭窗口」，其余「关闭」 */
export function oneLabel(item: ResItem): string {
  if (item.close === 'window' || item.object === 'worker' || item.object === 'terminal') return '关闭窗口';
  return item.object === 'worktree' || item.object === 'worktree-registration' ? '清理' : '关闭';
}

/** 单项确认的说明：后端给了就写这一项的 does 和 recover 原句；没给时写会失去什么 */
export function oneNote(item: ResItem): string {
  const said = [item.does, item.recover].filter((s) => s !== '');
  if (said.length) return said.join('。');
  if (oneLabel(item) === '关闭窗口') return '只关闭这个窗格，同标签页的其他窗格保留；窗口里的终端内容会丢失';
  if (item.onBranch === false) return '这个目录不在任何分支上，清理后这些提交无法找回';
  return '删除这个工作目录，看板不删分支';
}

/** 元信息行：工人写任务、所在目录、分支；空终端写空闲和所在目录；其余写大小和分支。窗口所在的目录常是主检出，写明不会删除 */
export function metaLines(item: ResItem): string[] {
  if (item.object === 'worker') {
    const lines: string[] = [];
    if (item.title) lines.push(`任务：${item.title}`);
    if (item.cwd) lines.push(`所在目录：${item.cwd}（不会删除）`);
    if (item.branch) lines.push(`分支：${item.branch}`);
    return lines;
  }
  if (item.object === 'terminal') {
    const lines: string[] = [];
    if (item.idle) lines.push(`空闲 ${item.idle}`);
    if (item.cwd) lines.push(`所在目录：${item.cwd}（不会删除）`);
    return lines;
  }
  const parts: string[] = [];
  if (item.size) parts.push(item.size);
  if (item.branch && item.object === 'worktree') parts.push(`分支 ${item.branch}`);
  return parts.length ? [parts.join(' · ')] : [];
}

export const TIMED_OUT = 'audit.py 超时'; // copy-ok: 解析后端报错原文

export interface Shown {
  /** 要不要列出三个区 */
  list: boolean;
  /** 清理按钮、复选框能不能出现（出错、列表失效时一个都不出现） */
  actions: boolean;
}

/** 检查失败时只有超时才留着上一次的列表；列表失效时照常列着但不给清理 */
export function whatShown(data: ResData | null, stale: boolean, failed: string | null): Shown {
  if (!data) return { list: false, actions: false };
  if (stale) return { list: true, actions: false };
  const hasList = data.checkedAt !== null || data.items.length > 0 || data.clean !== null;
  // 读不到回包（断线）：留着上一份列表，动作停用
  if (failed !== null && data.state !== 'error') return { list: hasList, actions: false };
  const errored = data.state === 'error';
  if (!errored) return { list: hasList, actions: true };
  const keeps = data.error.includes(TIMED_OUT) && data.checkedAt !== null && data.items.length > 0;
  return { list: keeps, actions: false };
}
