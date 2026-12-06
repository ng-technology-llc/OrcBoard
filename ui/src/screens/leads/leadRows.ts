/**
 * 领队列表的行数据（纯函数，不读时钟、不碰页面）
 *
 * 依据：docs/design/shell.md「领队列表页（#leads）」。
 * - 有领队的项目各一行：置顶的排最前（按置顶先后），其余按名字（zh-CN），与左栏同一个顺序（model/rail-order，#1503）；
 * - 未设置领队的项目另列一段，同样按名字排；
 * - 状态词与左栏同一套阶梯（model/status 的 leadStatusWord），两处不会各说各的；
 * - 工人数只经 model/counts.ts 的 countsOf 取；
 * - 待办数扣掉本机已点「已处理」的项（handled 由页面传入，与左栏同一判定，#2600）。
 *
 * 不变式：没有类型断言（as const 除外）。
 */

import type { Board, Project } from '../../api/types';
import { getLeadHealth, type LeadMonitorLevel } from '../../api/guards';
import { computeProjectCounts, countsOf, type ProjectCounts } from '../../model/counts';
import { doingText } from '../../model/progress';
import { orderLeads, railPinsOf } from '../../model/rail-order';
import type { HandledRecordLike } from '../../model/asks';
import { countsWithHandled, leadStatusWord, type StatusTone } from '../../model/status';

export interface LeadMonitorBadge {
  level: LeadMonitorLevel;
  tone: StatusTone;
  mark: string;
  word: string;
  reason: string;
  paused: boolean;
  mergePaused: boolean;
  inspecting: boolean;
}

export interface LeadListRow {
  id: string;
  name: string;
  tone: StatusTone;
  mark: string;
  word: string;
  /** 只有红、琥珀、蓝的状态词写在第二行，其余只留记号（shell.md） */
  wordShown: boolean;
  /** 第二行：领队自己的状态和进行中的工单（不写「领队空闲」「没有进行中的工单」） */
  line: string;
  /** 需要你看的（左栏里是红、琥珀或蓝的词） */
  need: boolean;
  /** 有题待你回答（countsOf 的 asking > 0）；「待办」虽然也是红，不算（#1771） */
  asking: boolean;
  /** 在看板的置顶列表里（手机列表给这一行显示实心钉，#1941） */
  pinned: boolean;
  /** 什么都没发生的行（领队空闲、没有进行中的工单、不是红琥珀蓝且无监控告警）：只有一行，行尾写「空闲」 */
  idle: boolean;
  /** 领队监控三档健康状态与一句话异常提示（无 monitor 字段时为 null） */
  monitor: LeadMonitorBadge | null;
}

export interface UnassignedRow {
  id: string;
  name: string;
  tone: StatusTone;
  mark: string;
  word: string;
  wordShown: boolean;
  need: boolean;
}

export interface LeadListModel {
  leads: LeadListRow[];
  unassigned: UnassignedRow[];
}

const TONES_WITH_WORD: ReadonlySet<StatusTone> = new Set<StatusTone>(['red', 'amber', 'blue']);

function nameOf(project: Project): string {
  return project.name || project.id;
}

function byName(a: Project, b: Project): number {
  return nameOf(a).localeCompare(nameOf(b), 'zh-CN');
}

/**
 * 领队那一行的第二行：只写在干什么（领队工作中 / 进行中的工单，用 model/progress 的 doingText）；
 * 不再产出「领队空闲」「没有进行中的工单」这两种字样（#2347）。
 */
export function leadListLine(project: Project): string {
  const parts: string[] = [];
  if (project.lead?.status === 'working') parts.push('领队工作中');
  const doing = doingText(project);
  if (doing) parts.push(doing);
  return parts.join(' · ');
}

function statusOf(
  project: Project,
  isDisconnected: boolean,
  pc: ProjectCounts,
): { tone: StatusTone; mark: string; word: string; need: boolean } {
  const s = leadStatusWord(project, isDisconnected, pc);
  return { tone: s.tone, mark: s.mark, word: s.word, need: TONES_WITH_WORD.has(s.tone) };
}

function monitorOf(project: Project): LeadMonitorBadge | null {
  const mon = getLeadHealth(project.lead)?.monitor;
  if (!mon) return null;
  const toneAndMark: Record<LeadMonitorLevel, { tone: StatusTone; mark: string; word: string }> = {
    red: { tone: 'red', mark: '●', word: '需介入' },
    amber: { tone: 'amber', mark: '▲', word: '预警' },
    normal: { tone: 'green', mark: '✓', word: '正常' },
  };
  const badge = toneAndMark[mon.level];
  const matched = mon.reasons.find((r) => r.level === mon.level) ?? mon.reasons[0];
  let reason = matched?.message.trim() ?? '';
  if (!reason && mon.level !== 'normal') {
    reason = (mon.inspect_summary ?? '').trim();
  }
  if (!reason && mon.dispatch_paused) {
    reason = mon.merge_paused ? '已暂停派单与自动合并' : '已暂停派单';
  }
  return {
    level: mon.level,
    tone: badge.tone,
    mark: badge.mark,
    word: badge.word,
    reason,
    paused: mon.dispatch_paused,
    mergePaused: mon.merge_paused,
    inspecting: mon.inspect_status === 'running',
  };
}

/**
 * 把看板数据排成领队列表的两段
 */
export function buildLeadList(
  board: Board | undefined,
  isDisconnected: boolean,
  handled?: ReadonlyMap<string, HandledRecordLike>,
): LeadListModel {
  const projects = board?.board?.projects ?? [];
  const counts = board?.board ? countsOf(board) : null;
  const countsFor = (p: Project): ProjectCounts =>
    countsWithHandled(p, counts?.byProject[p.id] ?? computeProjectCounts(p), handled);

  const pins = railPinsOf(board);
  const withLead = orderLeads(
    projects.filter((p) => Boolean(p.lead)).map((p) => ({ id: p.id, name: nameOf(p), project: p })),
    pins,
  ).map((item) => item.project);
  const withoutLead = projects.filter((p) => !p.lead).sort(byName);

  const leads: LeadListRow[] = withLead.map((p) => {
    const pc = countsFor(p);
    const st = statusOf(p, isDisconnected, pc);
    const line = leadListLine(p);
    const wordShown = TONES_WITH_WORD.has(st.tone);
    const monitor = monitorOf(p);
    const hasMonitorAlert = Boolean(monitor && (monitor.level !== 'normal' || monitor.paused || monitor.inspecting));
    return {
      id: p.id,
      name: nameOf(p),
      tone: st.tone,
      mark: st.mark,
      word: st.word,
      wordShown,
      line,
      need: st.need,
      asking: !isDisconnected && pc.asking > 0,
      pinned: pins.includes(p.id),
      idle: !isDisconnected && st.tone === 'end' && line === '' && !hasMonitorAlert,
      monitor,
    };
  });

  const unassigned: UnassignedRow[] = withoutLead.map((p) => {
    const st = statusOf(p, isDisconnected, countsFor(p));
    return {
      id: p.id,
      name: nameOf(p),
      tone: st.tone,
      mark: st.mark,
      word: st.word,
      wordShown: TONES_WITH_WORD.has(st.tone),
      need: st.need,
    };
  });

  return { leads, unassigned };
}

/**
 * 领队页页头的一行小结（#1377）：有领队的项目数、其中待你回答的项目数、未设置领队的项目数。
 * 待你回答只数有题待你回答的项目；只有异常、待查看或待办的不算（#1771）。
 * 没有项目时返回空串，页头不画。
 */
export function leadSummaryLine(model: LeadListModel): string {
  const parts: string[] = [];
  if (model.leads.length > 0) parts.push(`${model.leads.length} 个项目有领队`);
  const asking = model.leads.filter((row) => row.asking).length;
  if (asking > 0) parts.push(`${asking} 个项目待你回答`);
  if (model.unassigned.length > 0) parts.push(`${model.unassigned.length} 个项目未设置领队`);
  return parts.join(' · ');
}

/**
 * 自动通知开关的当前值。看板没有 auto_notify 段（null）时开关不显示；
 * 有段但没写 enabled 时按开着算（与旧页面 `enabled !== false` 一致）。
 */
export function autoNotifyEnabled(board: Board | undefined): boolean | null {
  const raw: unknown = board?.board?.auto_notify;
  if (typeof raw !== 'object' || raw === null) return null;
  const enabled: unknown = Reflect.get(raw, 'enabled');
  return typeof enabled === 'boolean' ? enabled : true;
}

/** 圆头像里的字（#1653）：挪到 model/avatarText，四处共用（#1761）；这里照旧导出，引用它的地方不用改 */
export { avatarText } from '../../model/avatarText';
