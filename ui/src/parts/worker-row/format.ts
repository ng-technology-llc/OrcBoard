/**
 * 工人一行的纯函数：状态词、现状一行、时长写法、终端尾部行。
 * 不做任何请求，不读时钟；时间都以秒数入参。
 * 不变式：没有类型断言（as const 除外）。
 */

import { workerStatus } from '../../model/rows';
import type { StatusDescriptor } from '../../model/status';
import type { WorkerActivity, WorkerRowAgent } from './types';

/** 现状读取超过这个秒数，才写「数据读取于」并换成陈旧样式 */
export const WORKER_READ_STALE_SECONDS = 60;

/** 终端正文最多显示的非空行数 */
export const TERMINAL_TAIL_LINES = 15;

const TOOL_NAMES: Readonly<Record<string, string>> = {
  Bash: '执行命令',
  Edit: '修改文件',
  Write: '修改文件',
  NotebookEdit: '修改文件',
  Read: '读取文件',
  Agent: '分派子任务',
  Monitor: '等待监视任务',
  WebFetch: '查询网页',
  WebSearch: '查询网页',
  // agy 的工人不报具体工具，只报通用名 tool（collect/transcript_progress.py）
  tool: '调用工具',
};

/** 工具名译成页面上的说法；表里没有的原样显示。 */
export function toolLabel(tool: string): string {
  return TOOL_NAMES[tool] ?? tool;
}

/**
 * 时长写法：42 → 「42 秒」，95 → 「1 分 35 秒」，120 → 「2 分钟」，3700 → 「1 小时 1 分」。
 */
export function formatSpan(seconds: number): string {
  const total = Math.max(0, Math.floor(seconds));
  if (total < 60) return `${total} 秒`;
  const minutes = Math.floor(total / 60);
  const rest = total % 60;
  if (minutes < 60) {
    return rest === 0 ? `${minutes} 分钟` : `${minutes} 分 ${rest} 秒`;
  }
  const hours = Math.floor(minutes / 60);
  const restMinutes = minutes % 60;
  return restMinutes === 0 ? `${hours} 小时` : `${hours} 小时 ${restMinutes} 分`;
}

/**
 * 时长起点不精确（行里 exact 为假）时，时长前写「至少 」（#2656）：
 * 看板第一次见到远程 agent 时不知道它在这个状态里待了多久，for_seconds 只从看板见到它算起。
 * 只按行里的字段判：exact 为真或没有这个字段时原样；时长为 0（没有数据）或写出来不是数字开头
 * （如「不到 1 分钟」）时也不写。工人行、详情状态行用 formatSpan，首页用 formatDuration，由 format 传入。
 */
export function atLeastSpan(
  seconds: number,
  exact: boolean | null | undefined,
  format: (seconds: number) => string = formatSpan,
): string {
  const text = format(seconds);
  return exact === false && seconds > 0 && /^\d/.test(text) ? `至少 ${text}` : text;
}

/** 行里的 exact（接口必有字段；首页用的 model/progress 的 Agent 类型没声明它，从这里读） */
export function exactOf(row: object): boolean | undefined {
  return 'exact' in row && typeof row.exact === 'boolean' ? row.exact : undefined;
}

/** 相对时长：5 → 「5 秒前」，95 → 「1 分 35 秒前」。 */
export function formatAgo(seconds: number): string {
  return `${formatSpan(seconds)}前`;
}

/** 工人状态词与记号，口径来自 model/rows.ts 的 workerStatus（#431）。 */
export function workerDescriptor(agent: WorkerRowAgent): StatusDescriptor & { kind: string } {
  const kind = workerStatus(agent);
  switch (kind) {
    case 'working':
      return { kind, tone: 'doing', mark: '✻', word: '正在进行' };
    case 'wait':
      return { kind, tone: 'wait', mark: '○', word: '等待' };
    case 'idle':
      return { kind, tone: 'end', mark: '–', word: '空闲' };
    case 'stuck':
      return { kind, tone: 'amber', mark: '▲', word: agent.anomaly || '停滞' };
    case 'done':
      return { kind, tone: 'green', mark: '✓', word: '已结束' };
    case 'unknown':
      return { kind, tone: 'amber', mark: '▲', word: '状态不明' };
  }
}

export interface LiveLine {
  /** 现状正文，如「正在执行命令：跑整套检查 · 已 42 秒」 */
  text: string;
  /** 现状读取是否已超过陈旧阈值 */
  stale: boolean;
  /** 陈旧时写在后面的「数据读取于 …」，否则为 null */
  readNote: string | null;
}

function agoOf(seconds: number | null | undefined): string {
  return seconds == null ? '' : ` · ${formatAgo(seconds)}`;
}

/**
 * 现状一行（B-workbench-702..704）：
 * - 结束的工人只写它最后说的那一句；
 * - 正在执行工具时写「正在…· 已 N 秒」；
 * - 否则写最新一条消息，再否则写上一步；
 * - 没有任何活动记录则返回 null。
 */
export function liveLineOf(agent: WorkerRowAgent): LiveLine | null {
  const act: WorkerActivity | null | undefined = agent.activity;
  if (!act) return null;

  const kind = workerStatus(agent);
  const tool = act.tool ? `${toolLabel(act.tool)}${act.what ? `：${act.what}` : ''}` : '';
  let text = '';

  if (kind === 'done') {
    if (act.said) text = `最后消息：${act.said}${agoOf(act.said_seconds)}`;
  } else if (act.tool_running && act.tool) {
    const took = act.tool_seconds == null ? '' : ` · 已 ${formatSpan(act.tool_seconds)}`;
    text = `正在${tool}${took}`;
  } else if (act.said) {
    text = `最新消息：${act.said}${agoOf(act.said_seconds)}`;
  } else if (act.tool) {
    text = `上一步 ${tool}${agoOf(act.tool_seconds)}`;
  }

  if (!text) return null;

  const readSeconds = act.read_seconds ?? null;
  const stale = readSeconds !== null && readSeconds > WORKER_READ_STALE_SECONDS;
  return {
    text,
    stale,
    readNote: stale && readSeconds !== null ? `数据读取于 ${formatAgo(readSeconds)}` : null,
  };
}

/** 终端正文：去掉空行，取最后 TERMINAL_TAIL_LINES 行，原样保留（不解析标记）。 */
export function terminalTail(text: string | null | undefined): string {
  const lines = String(text ?? '')
    .split(/\r?\n/)
    .filter((line) => line.trim() !== '');
  return lines.slice(-TERMINAL_TAIL_LINES).join('\n');
}
