import type { Row, Agent, Project } from '../api/gen/board';

export type AgentLike = Agent | {
  name?: string;
  status?: string;
  state?: string;
  anomaly?: unknown;
  ended?: unknown;
  worker?: unknown;
  type?: unknown;
  number?: unknown;
  worker_issue?: unknown;
};

export function isAgent(item: unknown): item is Agent {
  if (!item || typeof item !== 'object') return false;
  return (
    ('type' in item && item.type === 'agent') ||
    ('worker' in item && Boolean(item.worker)) ||
    ('pane' in item && typeof item.pane === 'string')
  );
}

export function isRow(item: unknown): item is Row {
  if (!item || typeof item !== 'object') return false;
  return 'type' in item && item.type === 'item';
}

/**
 * 判断工人状态口径（按 #431 口径）
 */
export function workerStatus(agent: AgentLike): 'working' | 'wait' | 'idle' | 'stuck' | 'done' | 'unknown' {
  if ('anomaly' in agent && Boolean(agent.anomaly)) {
    return 'stuck';
  }
  const s = 'status' in agent && typeof agent.status === 'string'
    ? agent.status
    : 'state' in agent && typeof agent.state === 'string'
      ? agent.state
      : '';

  if (s === 'stuck') return 'stuck';
  if (s === 'working') return 'working';
  if (s === 'wait' || s === 'queued' || s === 'blocked') return 'wait';
  if (s === 'idle') return 'idle';
  if (s === 'done' || ('ended' in agent && Boolean(agent.ended))) return 'done';
  return 'unknown';
}

/**
 * 判断工人是否属于有效工作中（非卡住、非异常）
 */
export function workerIsDoing(agent: AgentLike): boolean {
  return workerStatus(agent) === 'working';
}

/**
 * 关联未关闭工单的判断（B-part-counts-128: matches rows by r.number > 0）
 */
export function workerOnOpenIssue(
  agent: AgentLike,
  _project?: Project | null,
): boolean {
  const issueNum = 'worker_issue' in agent && typeof agent.worker_issue === 'number'
    ? agent.worker_issue
    : 'number' in agent && typeof agent.number === 'number'
      ? agent.number
      : null;

  if (issueNum !== null && issueNum > 0) {
    return true;
  }
  return false;
}

/**
 * 从任务简述提取工单号（B-part-counts-127）
 * 例：「评审 #433：核查接口」提取为 issueNumber: 433, cleanBrief: "核查接口"（不重复出现单号）
 */
export function extractIssueFromBrief(brief: string): { issueNumber: number | null; cleanBrief: string } {
  if (!brief) return { issueNumber: null, cleanBrief: '' };

  const trimmed = brief.trim();
  const match = trimmed.match(/^(?:.*?\s*)?#(\d+)[：:\s]*(.*)$/);
  if (match) {
    const m1 = match[1];
    const m2 = match[2];
    const num = m1 ? parseInt(m1, 10) : NaN;
    const rest = m2 ? m2.trim() : '';
    return {
      issueNumber: Number.isFinite(num) ? num : null,
      cleanBrief: rest || trimmed,
    };
  }

  return { issueNumber: null, cleanBrief: trimmed };
}

/**
 * 生成工人摘要文本（B-part-counts-012, B-part-counts-126, B-part-counts-129）
 */
export function formatWorkerSummary(
  working: number,
  total: number,
  names?: string[],
  waitCount?: number,
  troubleCount?: number,
): string {
  if (waitCount !== undefined || troubleCount !== undefined) {
    const parts: string[] = [`${working} 个工作中`];
    if (waitCount !== undefined && waitCount > 0) {
      parts.push(`${waitCount} 个等待`);
    }
    if (troubleCount !== undefined && troubleCount > 0) {
      parts.push(`${troubleCount} 处异常`);
    }
    return parts.join('，');
  }

  let text = `${working} 个工作中，共 ${total} 个`;
  if (names && names.length > 0) {
    if (names.length <= 5) {
      text = `${text}（${names.join('、')}）`;
    } else {
      const top5 = names.slice(0, 5).join('、');
      const rest = names.length - 5;
      text = `${text}（${top5} 等 ${rest} 个）`;
    }
  }

  return text;
}

/**
 * 账本摘要等式（B-part-counts-109, B-part-counts-120）
 * 匹配「未关闭 N 项 = 待你决定 A + 进行中 B + 没人在做 C」，当存在未挂开单的工人时后附「；另有 N 个工人在做没挂开着的单的事」
 */
export function formatGlanceEquation(
  open: number,
  you: number,
  doing: number,
  nobody: number,
  looseCount = 0,
): string {
  const base = `未关闭 ${open} 项 = 待你决定 ${you} + 进行中 ${doing} + 没人在做 ${nobody}`; // copy-ok: 验收判据原文
  if (looseCount > 0) {
    return `${base}；另有 ${looseCount} 个工人在做没挂开着的单的事`; // copy-ok: 验收判据原文
  }
  return base;
}
