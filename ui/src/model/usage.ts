/**
 * 模型用量面板纯函数（排序、重置时间、读数时间、页脚）
 * 与用量判定（#2384：剩余、红黄灰绿、号可用与整号用满、恢复时间、总览，面板、左栏、抽屉共用这一处）
 * #2427：agy 号被限流的组（group_limited_until 里时刻在将来）按用满算，窗口已用 ≥ 99.5% 按用满算；
 * agy 号的「额度已满」按组写（groupLimitedText），不再写不带组名的账号级那一行。
 *
 * 规范：now 统一由参数传入（毫秒时间戳，如 Date.now()）；接口时刻为 Unix 秒。
 * 格式化函数只在这一处，#2286 顶条复用。
 * 不变式：没有类型断言（as const 除外）；不引用 React 和运行时的 api/。
 */

import type { ApiUsage, UsageAccount, UsageTool, UsageWindow } from '../api/gen/endpoints/usage';
import { ago, clock } from './time';

const MINUTE_MS = 60 * 1000;
const HOUR_MS = 60 * MINUTE_MS;
const DAY_MS = 24 * HOUR_MS;

/** 窗口重置时间文字；resets_at 为空返回空字符串。 */
export function resetText(w: UsageWindow, now: number): string {
  if (w.resets_at == null || !Number.isFinite(w.resets_at)) return '';
  const diffMs = w.resets_at * 1000 - now;
  if (diffMs <= 0) return '已到重置时间';
  if (diffMs < HOUR_MS) {
    const minutes = Math.max(1, Math.floor(diffMs / MINUTE_MS));
    return `${minutes} 分钟后重置`;
  }
  if (diffMs < DAY_MS) {
    const totalMinutes = Math.floor(diffMs / MINUTE_MS);
    const hours = Math.floor(totalMinutes / 60);
    const minutes = totalMinutes % 60;
    return minutes > 0 ? `${hours} 小时 ${minutes} 分钟后重置` : `${hours} 小时后重置`;
  }
  const formatted = clock(w.resets_at, now);
  return formatted ? `${formatted} 重置` : '';
}

/** 某次读取时刻文字；为 null 返回「未读取过」。 */
export function readAtText(unixSec: number | null, now: number): string {
  if (unixSec == null || !Number.isFinite(unixSec)) return '未读取过';
  const rel = ago(unixSec, now);
  return rel ? `${rel}读取` : '未读取过';
}

/** 账号最近读取时间文字。 */
export function seenText(a: UsageAccount, now: number): string {
  return readAtText(a.seen_at, now);
}

/** 窗口显示名：有分组时为「分组 窗口」，否则直接取 label。 */
export function windowName(w: UsageWindow): string {
  return w.group ? `${w.group} ${w.label}` : w.label;
}

/** agy 号：窗口带 group；Claude 号的窗口没有 group。 */
const isAgyAccount = (a: UsageAccount): boolean => a.windows.some((w) => w.group != null);

/** 限流恢复文字；limited_until 不在将来时、agy 号（按组写，见 groupLimitedText）返回空字符串。 */
export function limitedText(a: UsageAccount, now: number): string {
  if (isAgyAccount(a)) return '';
  if (a.limited_until == null || !Number.isFinite(a.limited_until)) return '';
  if (a.limited_until * 1000 <= now) return '';
  const when = clock(a.limited_until, now);
  return when ? `额度已满，${when} 恢复` : '';
}

const TOOL_CLI: Record<UsageTool['id'], string> = {
  claude: 'claude-swap',
  agy: 'agy-swap',
};

/** accounts 非空的工具（保持 tools 原有先后）；回包未到或全为空时返回 []。 */
export function visibleTools(usage: ApiUsage | undefined): readonly UsageTool[] {
  if (!usage) return [];
  return usage.tools.filter((t) => t.accounts.length > 0);
}

/** 页脚工具与版本一行文字。 */
export function footerText(tools: readonly UsageTool[]): string {
  return tools
    .map((t) => (t.version ? `${TOOL_CLI[t.id]} ${t.version}` : TOOL_CLI[t.id]))
    .join(' · ');
}

// ── #2384 用量判定（规则见 docs/design/usage-panel.md「展示内容与文字规则」「颜色与不提醒」） ──

/** agy-swap 的 EXHAUSTED：已用 ≥ 99.5% 的窗口按用满算。 */
const EXHAUSTED_PCT = 99.5;

/** 窗口剩余：round(100 − used_pct)，夹在 0–100；已用 ≥ 99.5% 为 0。 */
export function remainingOf(w: UsageWindow): number {
  if (w.used_pct >= EXHAUSTED_PCT) return 0;
  const left = Math.round(100 - w.used_pct);
  return left <= 0 ? 0 : Math.min(100, left);
}

/** 窗口剩余文字「剩 N%」。 */
export function remainText(w: UsageWindow): string {
  return `剩 ${remainingOf(w)}%`;
}

/** 窗口用满 = 剩 0（已用 ≥ 99.5%）。 */
const isFull = (w: UsageWindow): boolean => remainingOf(w) === 0;

/** 颜色档：剩 ≥ 50 绿、20–49 琥珀、1–19 红、0（用满）灰。 */
export type UsageLevel = 'green' | 'amber' | 'red' | 'gray';

/** 窗口颜色档；号读数陈旧、窗口所在的组被限流时一律灰。 */
export function levelOf(w: UsageWindow, a: UsageAccount, now: number = Date.now()): UsageLevel {
  if (a.stale) return 'gray';
  if (w.group != null && groupLimitedUntil(a, w.group, now) != null) return 'gray';
  const left = remainingOf(w);
  if (left >= 50) return 'green';
  if (left >= 20) return 'amber';
  if (left >= 1) return 'red';
  return 'gray';
}

/** agy 的两类，按窗口 group 分；先后即总览里两项的先后。 */
const AGY_GROUPS = ['Gemini', 'Claude/GPT'] as const;
type AgyGroup = (typeof AGY_GROUPS)[number];

const isAgyGroup = (g: string): g is AgyGroup => g === 'Gemini' || g === 'Claude/GPT';

/** agy 号某组的限流截止时刻（Unix 秒）；不是 agy 的组、没被限或时刻已过去为 null。 */
function groupLimitedUntil(a: UsageAccount, group: string, now: number): number | null {
  if (!isAgyGroup(group)) return null;
  const until = a.group_limited_until[group];
  if (until == null || !Number.isFinite(until) || until * 1000 <= now) return null;
  return until;
}

/** 窗口按用满显示：剩 0，或所在的组被限流。 */
export function windowFull(w: UsageWindow, a: UsageAccount, now: number = Date.now()): boolean {
  return isFull(w) || (w.group != null && groupLimitedUntil(a, w.group, now) != null);
}

/** 某组被限流时写在这一组窗口下面的一行「<组名> 额度已满，<时刻> 恢复」；没被限返回空字符串。 */
export function groupLimitedText(a: UsageAccount, group: string, now: number): string {
  const until = groupLimitedUntil(a, group, now);
  if (until == null) return '';
  const when = clock(until, now);
  return when ? `${group} 额度已满，${when} 恢复` : '';
}

/** 某一类（Claude 号即整号）的判定。 */
interface GroupJudgement {
  has: boolean;
  usable: boolean;
  full: boolean;
  /** 该类用满的窗口里最晚的 resets_at；有 null 或没用满为 null。 */
  recoversAt: number | null;
}

/** 号的判定结论。 */
export interface UsageJudgement {
  /** 可用：不陈旧、没停用、有窗口，有关的窗口都没用满（agy 至少一类可用）。 */
  usable: boolean;
  /** 整号用满：只给不陈旧、没停用的号；Claude 任一窗口用满，agy 这个号有的类都用满。 */
  full: boolean;
  /** 整号用满时的恢复时刻（Unix 秒），未知或没整号用满为 null。 */
  recoversAt: number | null;
  /** agy 整号用满时恢复时刻所属的类，Claude 号或未知为 null。 */
  recoversGroup: AgyGroup | null;
}

function latestReset(ws: readonly UsageWindow[]): number | null {
  let latest = -Infinity;
  for (const w of ws) {
    if (w.resets_at == null || !Number.isFinite(w.resets_at)) return null;
    latest = Math.max(latest, w.resets_at);
  }
  return Number.isFinite(latest) ? latest : null;
}

/** limitedUntil：这一组被限流的截止时刻（被限的组按用满算，恢复时间不早于它），没被限为 null。 */
function judgeGroup(ws: readonly UsageWindow[], ok: boolean, limitedUntil: number | null = null): GroupJudgement {
  const full = ws.filter(isFull);
  const reset = full.length > 0 ? latestReset(full) : null;
  let recoversAt = reset;
  if (limitedUntil != null) recoversAt = reset == null ? limitedUntil : Math.max(reset, limitedUntil);
  const exhausted = full.length > 0 || limitedUntil != null;
  return {
    has: ws.length > 0,
    usable: ok && ws.length > 0 && !exhausted,
    full: ok && exhausted,
    recoversAt: exhausted ? recoversAt : null,
  };
}

function agyGroups(a: UsageAccount, now: number): Record<AgyGroup, GroupJudgement> {
  const ok = !a.stale && !a.disabled;
  const of = (g: AgyGroup): GroupJudgement =>
    judgeGroup(a.windows.filter((w) => w.group === g), ok, groupLimitedUntil(a, g, now));
  return { Gemini: of('Gemini'), 'Claude/GPT': of('Claude/GPT') };
}

/** 号可用、整号用满与恢复时间（已定 3、4、5；#2427 被限流的组按用满算）。now 毫秒，默认现在。 */
export function judgeAccount(a: UsageAccount, now: number = Date.now()): UsageJudgement {
  const ok = !a.stale && !a.disabled;
  if (!isAgyAccount(a)) {
    const g = judgeGroup(a.windows, ok);
    return { usable: g.usable, full: g.full, recoversAt: g.full ? g.recoversAt : null, recoversGroup: null };
  }
  const groups = agyGroups(a, now);
  const present = AGY_GROUPS.filter((g) => groups[g].has);
  const usable = present.some((g) => groups[g].usable);
  const full = ok && present.length > 0 && present.every((g) => groups[g].full);
  if (!full) return { usable, full, recoversAt: null, recoversGroup: null };
  let recoversAt: number | null = null;
  let recoversGroup: AgyGroup | null = null;
  for (const g of present) {
    const r = groups[g].recoversAt;
    if (r != null && (recoversAt == null || r < recoversAt)) {
      recoversAt = r;
      recoversGroup = g;
    }
  }
  return { usable, full, recoversAt, recoversGroup };
}

/** 整号用满那一行；没整号用满返回空字符串。 */
export function fullLineText(a: UsageAccount, now: number = Date.now()): string {
  const j = judgeAccount(a, now);
  if (!j.full) return '';
  const when = j.recoversAt == null ? '' : clock(j.recoversAt, now);
  if (!when) return '已用满，恢复时间未知';
  return j.recoversGroup ? `已用满，${j.recoversGroup} ${when} 恢复` : `已用满，${when} 恢复`;
}

/** 当前账号 → 可用（窗口使用中多到少，再按号码）→ 整号用满（恢复早到晚，未知最后）→ 其余（陈旧、停用，按号码）；不修改原数组。 */
export function sortAccounts(accounts: readonly UsageAccount[], now: number = Date.now()): UsageAccount[] {
  const items = accounts.map((a) => {
    const j = judgeAccount(a, now);
    const rank = a.active ? 0 : j.usable ? 1 : j.full ? 2 : 3;
    return { a, j, rank };
  });
  items.sort((x, y) => {
    if (x.rank !== y.rank) return x.rank - y.rank;
    if (x.rank === 1 && x.a.windows_in_use !== y.a.windows_in_use) return y.a.windows_in_use - x.a.windows_in_use;
    if (x.rank === 2) {
      const rx = x.j.recoversAt ?? Infinity;
      const ry = y.j.recoversAt ?? Infinity;
      if (rx !== ry) return rx - ry;
    }
    return x.a.number - y.a.number;
  });
  return items.map((x) => x.a);
}

/** 总览一项：每个工具一项，agy 按类拆两项。 */
export interface UsageOverviewItem {
  name: 'Claude' | 'agy Gemini' | 'agy Claude/GPT';
  /** 可用的号数（agy 按类）。 */
  usable: number;
  /** 号总数。 */
  total: number;
  /** 这一类用满（不陈旧、没停用）的号里最早的已知恢复时刻（Unix 秒），没有为 null。 */
  earliest: number | null;
  /** 读数陈旧的号数，只挂在工具最后一项上，别的项为 0。 */
  staleCount: number;
}

function earliestOf(rs: readonly (number | null)[]): number | null {
  let min: number | null = null;
  for (const r of rs) if (r != null && (min == null || r < min)) min = r;
  return min;
}

/** 总览（已定 7），照 tools 的先后。 */
export function overviewOf(tools: readonly UsageTool[], now: number = Date.now()): UsageOverviewItem[] {
  const out: UsageOverviewItem[] = [];
  for (const t of tools) {
    const total = t.accounts.length;
    const staleCount = t.accounts.filter((a) => a.stale).length;
    if (t.id === 'claude') {
      const js = t.accounts.map((a) => judgeAccount(a, now));
      out.push({
        name: 'Claude',
        usable: js.filter((j) => j.usable).length,
        total,
        earliest: earliestOf(js.filter((j) => j.full).map((j) => j.recoversAt)),
        staleCount,
      });
      continue;
    }
    const gs = t.accounts.map((a) => agyGroups(a, now));
    AGY_GROUPS.forEach((g, i) => {
      out.push({
        name: g === 'Gemini' ? 'agy Gemini' : 'agy Claude/GPT',
        usable: gs.filter((x) => x[g].usable).length,
        total,
        earliest: earliestOf(gs.filter((x) => x[g].full).map((x) => x[g].recoversAt)),
        staleCount: i === AGY_GROUPS.length - 1 ? staleCount : 0,
      });
    });
  }
  return out;
}

/** 总览文字：一行「Claude 可用 3/4」，灰字「最早 <时刻> 恢复」「N 个读数陈旧」用「 · 」连，都没有为空字符串。 */
export function overviewText(item: UsageOverviewItem): { line: string; detail: string } {
  const parts: string[] = [];
  const when = item.earliest == null ? '' : clock(item.earliest);
  if (when) parts.push(`最早 ${when} 恢复`);
  if (item.staleCount > 0) parts.push(`${item.staleCount} 个读数陈旧`);
  return { line: `${item.name} 可用 ${item.usable}/${item.total}`, detail: parts.join(' · ') };
}

// ── #2682 左栏和「更多」里的用量条 ──

/** 用量条的一项：一个有账号的工具、它的当前账号，以及要画的那一个窗口（整号用满或没有窗口时为 null）。 */
export interface UsageStripRow {
  tool: UsageTool;
  account: UsageAccount;
  window: UsageWindow | null;
}

/** 用量条里的账号显示名：有别名写别名；没有别名写邮箱 @ 前面那段；都没有写 label（「账号 N」）；不含 @。 */
export function stripAccountName(a: UsageAccount): string {
  const label = a.label.trim();
  const suffix = a.email ? ` · ${a.email}` : '';
  const stripped = Boolean(suffix && label.endsWith(suffix));
  let name = stripped ? label.slice(0, label.length - suffix.length).trim() : label;
  if (!stripped) {
    const sep = name.lastIndexOf(' · ');
    if (sep > 0 && name.slice(sep + 3).includes('@')) {
      name = name.slice(0, sep).trim();
    }
  }
  const at = name.indexOf('@');
  if (at >= 0) name = name.slice(0, at).trim();
  if (name) return name;
  if (a.email) {
    const emailAt = a.email.indexOf('@');
    const prefix = (emailAt >= 0 ? a.email.slice(0, emailAt) : a.email).trim();
    if (prefix) return prefix;
  }
  return `账号 ${a.number}`;
}

/** 从账号的窗口里挑剩余最少的那一个；windowFull 为真按 0 算，并列取靠前的；没有窗口时为 null。 */
function stripWindowOf(a: UsageAccount, now: number): UsageWindow | null {
  let best: UsageWindow | null = null;
  let bestLeft = Infinity;
  for (const w of a.windows) {
    const left = windowFull(w, a, now) ? 0 : remainingOf(w);
    if (left < bestLeft) {
      bestLeft = left;
      best = w;
    }
  }
  return best;
}

/** 用量条每一行的数据（照 tools 先后；accounts 为空的不出；不复制 tool、account 对象）。 */
export function stripRowsOf(tools: readonly UsageTool[], now: number = Date.now()): UsageStripRow[] {
  const out: UsageStripRow[] = [];
  for (const tool of tools) {
    if (tool.accounts.length === 0) continue;
    const account = tool.accounts.find((a) => a.active) ?? sortAccounts(tool.accounts, now)[0];
    if (!account) continue;
    const window = judgeAccount(account, now).full ? null : stripWindowOf(account, now);
    out.push({ tool, account, window });
  }
  return out;
}

/** 用量条单行的补充文字与读屏一行字。 */
export function stripRowSummary(row: UsageStripRow, now: number = Date.now()): { name: string; detail: string; spoken: string } {
  const name = stripAccountName(row.account);
  const detail = row.window ? `${windowName(row.window)} ${remainText(row.window)}` : fullLineText(row.account, now);
  const spoken = detail ? `${row.tool.name} ${name} ${detail}` : `${row.tool.name} ${name}`;
  return { name, detail, spoken };
}

/** 用量条按钮的读屏名字：「模型用量：<工具> <账号名> <窗口名> <剩余>；…」。 */
export function stripAriaLabel(rows: readonly UsageStripRow[], now: number = Date.now()): string {
  return `模型用量：${rows.map((r) => stripRowSummary(r, now).spoken).join('；')}`;
}
