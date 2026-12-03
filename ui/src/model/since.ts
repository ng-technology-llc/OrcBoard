/**
 * 「上次查看之后」一行的「完成」「领队回复」只数基准时刻之后的（#1498）。
 * 完成看 done_log 的 at（和首页「完成」列表同一份判定，首页 getHomeDoneItems）；
 * 领队回复看 last_exchange.lead.at。
 */
import type { Project } from '../api/gen/board';

/** 这两种去向的 issue 不算完成（与首页 home-data 同一份判定） */
const NOT_DONE_REASONS = new Set(['NOT_PLANNED', 'DUPLICATE']);

/** 时间字符串转毫秒；不是时间的返回 null */
function msOf(value: unknown): number | null {
  if (typeof value !== 'string' || value === '') return null;
  const ms = Date.parse(value);
  return Number.isFinite(ms) ? ms : null;
}

/**
 * 基准时刻之后完成的事项条数。规则与首页「完成」列表一致：合并的 PR 算一条；
 * 被这条 PR 关闭的 issue 不再单算；未做、重复的 issue 不算；没有标题的 issue 不算。
 */
export function doneSinceCount(project: Project | null | undefined, sinceMs: number): number {
  const log = Array.isArray(project?.done_log) ? project.done_log : [];
  const fresh = log.filter((e) => {
    const at = msOf(e?.at);
    return at !== null && at > sinceMs;
  });
  const closedByPr = new Set<number>();
  for (const e of fresh) {
    if (e.kind === 'pr' && Array.isArray(e.closes)) {
      for (const c of e.closes) closedByPr.add(c);
    }
  }
  let count = 0;
  for (const e of fresh) {
    if (e.kind === 'pr') {
      count += 1;
    } else if (e.kind === 'issue') {
      if (closedByPr.has(e.number)) continue;
      if (NOT_DONE_REASONS.has(String(e.reason ?? '').toUpperCase())) continue;
      if (!String(e.title ?? '').trim()) continue;
      count += 1;
    }
  }
  return count;
}

/**
 * 领队回复几条：领队回复了、不是在等你回答（needs_you 且不是 decide，也没有没回答的题；
 * 已回答待确认的题 answered 仍为 false、按 awaiting_confirm 认，不算在等你回答，#2471），
 * 并且这条回复的时刻晚于基准时刻，才算 1 条；否则 0 条。
 */
export function leadReplySince(project: Project | null | undefined, sinceMs: number): number {
  const lead = project?.lead;
  if (!lead) return 0;
  const waitingForAnswer = (lead.report?.asks ?? []).some(
    (a) => !a.answered && !a.awaiting_confirm && !a.cleared && !a.dismissed,
  );
  const replied = Boolean(lead.needs_you) && !lead.decide && !waitingForAnswer;
  const at = msOf(lead.last_exchange?.lead?.at);
  return replied && at !== null && at > sinceMs ? 1 : 0;
}
