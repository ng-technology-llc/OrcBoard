import type { Row, Agent, Project } from '../api/gen/board';
import { isActionEntryHandled, type HandledRecordLike } from './asks';
import { isGlanceProject, projectActionEntries, type ProjectCounts } from './counts';

export type StatusTone = 'red' | 'amber' | 'blue' | 'green' | 'doing' | 'wait' | 'end';

export interface StatusDescriptor {
  tone: StatusTone;
  mark: string;
  word: string;
}

export const TONE_MARKS: Record<StatusTone, string> = {
  red: '●',
  amber: '▲',
  blue: '◆',
  green: '✓',
  doing: '✻',
  wait: '○',
  end: '–',
} as const;

// 这几张表按字符串查状态词，词不只来自看板任务行：工单列表、项目一览还给「进行中」「待你批准」等。
// 看板契约只列后台真产出的值（#2478），表里另外几个词留着，键的类型在生成枚举上补回它们。
export type StageEnum = NonNullable<Row['stage']> | '进行中' | '待你批准';
export type RowStatusEnum = NonNullable<Row['status']> | 'blocked' | 'unknown';
export type AgentStatusEnum = NonNullable<Agent['status']> | 'queued';

/**
 * 阶段到五档状态描述的映射（穷举）
 */
export const STAGE_STATUS_TABLE: Record<StageEnum, StatusDescriptor> = {
  '已关闭': { tone: 'end', mark: '–', word: '已关闭' },
  '已合并': { tone: 'green', mark: '✓', word: '已合并' },
  '已完成': { tone: 'green', mark: '✓', word: '已完成' },
  '进行中': { tone: 'doing', mark: '✻', word: '进行中' },
  '待你决定': { tone: 'red', mark: '●', word: '待你决定' },
  '待你批准': { tone: 'red', mark: '●', word: '待你批准' },
  '评审中': { tone: 'wait', mark: '○', word: '等待评审' },
  '实现中': { tone: 'doing', mark: '✻', word: '实现中' },
  'CI 未通过': { tone: 'amber', mark: '▲', word: '未通过' },
  'CI 运行中': { tone: 'doing', mark: '✻', word: '运行中' },
  '待合并': { tone: 'wait', mark: '○', word: '待合并' },
  'PR 已开': { tone: 'wait', mark: '○', word: '已开 PR' },
  '排队中': { tone: 'wait', mark: '○', word: '排队中' },
  '未开始': { tone: 'wait', mark: '○', word: '未开始' },
  '协调中': { tone: 'doing', mark: '✻', word: '协调中' },
  '待查看': { tone: 'blue', mark: '◆', word: '待查看' },
  '空闲': { tone: 'end', mark: '–', word: '空闲' },
  '搁置': { tone: 'end', mark: '–', word: '搁置' },
} as const;

/**
 * 行状态基础映射
 */
export const ROW_STATUS_TABLE: Record<RowStatusEnum, StatusDescriptor> = {
  need: { tone: 'red', mark: '●', word: '待你决定' },
  working: { tone: 'doing', mark: '✻', word: '工作中' },
  idle: { tone: 'end', mark: '–', word: '空闲' },
  queued: { tone: 'wait', mark: '○', word: '排队中' },
  done: { tone: 'green', mark: '✓', word: '已完成' },
  blocked: { tone: 'red', mark: '●', word: '等待回复' },
  unknown: { tone: 'amber', mark: '▲', word: '状态不明' },
} as const;

/**
 * 工人状态映射
 */
export const AGENT_STATUS_TABLE: Record<AgentStatusEnum, StatusDescriptor> = {
  working: { tone: 'doing', mark: '✻', word: '工作中' },
  blocked: { tone: 'red', mark: '●', word: '等待回复' },
  done: { tone: 'green', mark: '✓', word: '已完成一轮' },
  idle: { tone: 'end', mark: '–', word: '空闲' },
  queued: { tone: 'wait', mark: '○', word: '排队中' },
  unknown: { tone: 'amber', mark: '▲', word: '状态不明' },
} as const;

function isStageEnum(val: string): val is StageEnum {
  return Object.prototype.hasOwnProperty.call(STAGE_STATUS_TABLE, val);
}

function isRowStatusEnum(val: string): val is RowStatusEnum {
  return Object.prototype.hasOwnProperty.call(ROW_STATUS_TABLE, val);
}

function isAgentStatusEnum(val: string): val is AgentStatusEnum {
  return Object.prototype.hasOwnProperty.call(AGENT_STATUS_TABLE, val);
}

function isRecord(val: unknown): val is Record<string, unknown> {
  return typeof val === 'object' && val !== null;
}

/**
 * 通用状态判定入口（纯函数）
 */
export function getStatusDescriptor(input: unknown): StatusDescriptor {
  if (typeof input === 'string') {
    const trimmed = input.trim();
    if (isStageEnum(trimmed)) {
      return STAGE_STATUS_TABLE[trimmed];
    }
    if (isRowStatusEnum(trimmed)) {
      return ROW_STATUS_TABLE[trimmed];
    }
    if (isAgentStatusEnum(trimmed)) {
      return AGENT_STATUS_TABLE[trimmed];
    }
    if (trimmed === '待你回答' || trimmed.startsWith('待你回答')) {
      return { tone: 'red', mark: '●', word: trimmed };
    }
    // 「待办」是界面新名（#1378）；后台文字里仍可能带旧名「待你操作」，两个都认
    if (trimmed === '待办' || trimmed.startsWith('待办 ')) {
      return { tone: 'red', mark: '●', word: trimmed };
    }
    if (trimmed === '待你操作' || trimmed.startsWith('待你操作')) {
      return { tone: 'red', mark: '●', word: trimmed };
    }
    // 首页右栏的「有人处理的异常」是灰 ○（领队已经在处理），要排在下面「带「异常」的都算琥珀」之前
    if (trimmed === '有人处理的异常') {
      return { tone: 'wait', mark: '○', word: trimmed };
    }
    // 首页折起行「未分配 N 项」是「暂无工人」的界面新名（#1474），同一档
    if (trimmed === '无人处理' || trimmed === '暂无工人' || trimmed === '未分配' || trimmed === '新增异常') {
      return { tone: 'amber', mark: '▲', word: trimmed };
    }
    if (trimmed === '停滞' || trimmed === 'stuck' || trimmed === '异常' || trimmed.includes('异常')) {
      return { tone: 'amber', mark: '▲', word: trimmed === 'stuck' ? '停滞' : trimmed };
    }
    if (trimmed === '额度用完' || trimmed === 'quota') {
      return { tone: 'amber', mark: '▲', word: '额度用完' };
    }
    if (trimmed === '待查看' || trimmed.includes('待查看')) {
      return { tone: 'blue', mark: '◆', word: trimmed };
    }
    if (trimmed === '已送达' || trimmed === '已处理' || trimmed === '已完成' || trimmed === '已通过') {
      return { tone: 'green', mark: '✓', word: trimmed };
    }
    if (trimmed === '工作中' || trimmed === '运行中' || trimmed === '实现中' || trimmed.includes('工作中')) {
      return { tone: 'doing', mark: '✻', word: trimmed };
    }
    if (trimmed === '排队中' || trimmed === '未安排' || trimmed === '待送达' || trimmed === '待领队确认' || trimmed === '未开始') {
      return { tone: 'wait', mark: '○', word: trimmed };
    }
    if (trimmed === '空闲' || trimmed === '已关闭' || trimmed === '已停止') {
      return { tone: 'end', mark: '–', word: trimmed };
    }
    return { tone: 'wait', mark: '○', word: trimmed };
  }

  if (isRecord(input)) {
    if (Boolean(input['anomaly']) || input['status'] === 'stuck') {
      return { tone: 'amber', mark: '▲', word: '停滞' };
    }
    const stage = input['stage'];
    if (typeof stage === 'string' && isStageEnum(stage)) {
      return STAGE_STATUS_TABLE[stage];
    }
    const status = input['status'];
    if (typeof status === 'string' && isAgentStatusEnum(status)) {
      return AGENT_STATUS_TABLE[status];
    }
  }

  return { tone: 'end', mark: '–', word: '空闲' };
}

/**
 * 领队的一个状态词（左栏、领队列表共用）。阶梯：
 *   断线中 →（没有领队：空闲）→ 待你回答 N → 待办 N → N 处异常 →
 *   待查看（model/counts 的 isGlanceProject：领队已回复、不用你回答）→ N 个工作中 → 工作中 → 空闲
 * 数全部从 countsOf 给出的 ProjectCounts 取，待查看由 isGlanceProject 统一判定，本函数不再自己数。
 */
export function leadStatusWord(
  project: import('../api/gen/board').Project,
  isDisconnected: boolean,
  counts: ProjectCounts,
): { tone: StatusTone; mark: string; word: string } {
  if (isDisconnected) return { tone: 'end', mark: '–', word: '断线中' };
  const lead = project.lead;
  if (!lead) return { tone: 'end', mark: '–', word: '空闲' };
  if (counts.asking > 0) return { tone: 'red', mark: '●', word: `待你回答 ${counts.asking}` };
  if (counts.action > 0) return { tone: 'red', mark: '●', word: `待办 ${counts.action}` };
  if (counts.anomalies > 0) return { tone: 'amber', mark: '▲', word: `${counts.anomalies} 处异常` };
  if (isGlanceProject(project)) {
    return { tone: 'blue', mark: '◆', word: '待查看' };
  }
  if (counts.workingWorkers > 0) return { tone: 'doing', mark: '✻', word: `${counts.workingWorkers} 个工作中` };
  if (lead.status === 'working') return { tone: 'doing', mark: '✻', word: '工作中' };
  return { tone: 'end', mark: '–', word: '空闲' };
}

/**
 * 一个项目还没处理的待办数：扣掉本机已点「已处理」且内容未变的项（#2600）。
 * 判定逐项用 model/asks 的 isActionEntryHandled，与手机底栏 countBoardTodo 同一份；没有记录时就是全部待办数。
 */
export function openActionCount(
  project: Project,
  handled?: ReadonlyMap<string, HandledRecordLike>,
): number {
  return projectActionEntries(project).filter((entry) => !isActionEntryHandled(entry, handled)).length;
}

/**
 * 把项目计数里的待办数换成扣掉本机已处理后的数（左栏、领队列表共用，#2600）；
 * 待你决定数跟着改，其余不动。
 */
export function countsWithHandled(
  project: Project,
  counts: ProjectCounts,
  handled?: ReadonlyMap<string, HandledRecordLike>,
): ProjectCounts {
  if (!handled || handled.size === 0) return counts;
  const action = openActionCount(project, handled);
  if (action === counts.action) return counts;
  return { ...counts, action, decide: counts.asking + action };
}

/**
 * 左栏领队按钮点进哪里：一律进该领队的对话页（#2600，改 #1508 的「待办进待你决定页那一项」）。
 * 待办卡在对话里按领队说这件事的时刻排着，待你决定页的条目不变。
 * 第二个参数是旧签名留下的计数，去向已不看它，传不传都一样。
 */
export function leadRailHref(project: Project, _counts?: ProjectCounts): string {
  return `#leads/${project.id || ''}`;
}
