import type { Board, Project, Agent } from '../api/gen/board';
import { countBoardAsking, countProjectAsking } from './asks';
export { extractProjectAsks, countBoardAsking, countProjectAsking } from './asks';
import { isAgent, formatGlanceEquation } from './rows';
import { anomalies as progressAnomalies, requests as progressRequests, whereabouts, type AnomalyEntry } from './progress';

export interface ProjectCounts {
  projectId: string;
  projectName: string;
  asking: number;
  action: number;
  decide: number;
  anomalies: number;
  workingWorkers: number;
  totalWorkers: number;
  openIssues: number;
  youIssues: number;
  doingIssues: number;
  nobodyIssues: number;
  closedIssues: number;
  looseCount: number;
  equation: string;
  /** 你交代的事中未完成的条数（待你操作、进行中、排队中、未安排） */
  unfinished: number;
  /** 异常（首页与工作台「新增异常」「异常」同一份判定） */
  unhandled: number;
  /** 暂无工人的事项（首页与工作台「暂无工人」同一份判定） */
  stalled: number;
}

/** 不算未完成的分组：已完成、不做、待领队确认（#678） */
const FINISHED_REQUEST_GROUPS = new Set(['done', 'declined', 'awaiting_lead', 'handed_off']);

export interface BoardCounts {
  /** 待你回答（来自领队未回答提问与对话框题，全站唯一） */
  asking: number;
  /** 待你操作（来自你交代的事中 waiting_owner 未被题目覆盖项，以及无题目的待操作） */
  action: number;
  /** 待你决定（待你回答 + 待你操作） */
  decide: number;
  /** 异常与报警总数 */
  anomalies: number;
  /** 有效工作中工人总数（排除卡住与异常） */
  workingWorkers: number;
  /** 工人总数 */
  totalWorkers: number;
  /** 你交代的事总数 */
  requests: number;
  /** 待查看事项总数 */
  glance: number;
  /** 没有 agent 的工作区数（board.idle 的条数，空闲工作区卡片用） */
  idle: number;
  /**
   * 存储清理里待你决定的项数：/api/board 的 resources_decide，后端只算一次；从没检查过时为 0（#2026）。
   * countsOf 总会给；可选只是为了不改其他画面手写的计数对象。
   */
  resourcesDecide?: number | undefined;
  /** 新动态完成的事项数 */
  since: number;
  /** 各项目细分计数 */
  byProject: Record<string, ProjectCounts>;
}

function isRecord(val: unknown): val is Record<string, unknown> {
  return typeof val === 'object' && val !== null;
}

/** 你交代的事里的一行（requests.rows）：只取下面这几个字段 */
export interface ActionRowInput {
  id: string;
  group: string | null;
  state: string | null;
  question_open: boolean;
  question_answered: boolean;
  said: string | null;
  said_at: string | null;
  shown_title: string | null;
  shown_now: string | null;
  next: string | null;
}

/** 发件箱里的一条（lead.held.items）：只取下面这几个字段 */
export interface ActionHeldInput {
  id: string;
  kind: string | null;
  status: string | null;
  text: string | null;
  created_at: string | null;
  status_at: string | null;
}

/**
 * 待你操作三种来源的输入：看板的完整 Project（api/gen/board）与首页用的精简 Project（model/progress）
 * 字段差得很多，这里只声明项目编号，requests、lead 按 unknown 读（两份结构就都传得进来）。
 */
export interface ActionProjectInput {
  id?: string;
  requests?: unknown;
  lead?: unknown;
}

/** 待你操作的一种来源：你交代的事的一行、领队的「操作」要求、发件箱里不确定或未送达的对话 */
export type ProjectActionSource = 'row' | 'operate' | 'held';

/**
 * 待你操作的一项：三种来源共用这一份枚举，条数就是 countProjectAction 的数。
 * `inboxKey` 是待你决定页里同一条的 key，首页点开落到那一条（#1221）。
 */
export type ProjectActionEntry =
  | { source: 'row'; inboxKey: string; at: string | null; row: ActionRowInput }
  | {
      source: 'operate';
      inboxKey: string;
      at: string | null;
      operate: { text: string; said: string; at: string };
    }
  | { source: 'held'; inboxKey: string; at: string | null; held: ActionHeldInput };

/**
 * 这个领队还有几道未回答的题（与 model/asks.ts 的 extractProjectAsks 同口径：
 * 对话框题还要求有选项；汇报里的题按 answered 和 awaiting_confirm 认）。
 * 只给「领队的操作要求要不要算」这个判定用；counts.test.ts 拿全部场景和 extractProjectAsks 对过。
 * 后端 domain/catchup.py 有同一份，改时一起改
 */
export function openAskCountOf(project: ActionProjectInput | null | undefined): number {
  const lead = project?.lead;
  if (!isRecord(lead)) return 0;
  let count = 0;
  const dialog = lead.dialog;
  if (isRecord(dialog)) {
    const hasQuestion = typeof dialog.question === 'string' && Boolean(dialog.question.trim());
    const hasToolId = typeof dialog.tool_id === 'string' && Boolean(dialog.tool_id.trim());
    const hasOptions = Array.isArray(dialog.options) && dialog.options.length > 0;
    if (hasQuestion && hasToolId && hasOptions) count++;
  }
  const report = lead.report;
  const asks = isRecord(report) ? report.asks : undefined;
  if (Array.isArray(asks)) {
    for (const ask of asks) {
      if (!isRecord(ask)) continue;
      const question = typeof ask.question === 'string' ? ask.question.trim() : '';
      if (!question) continue;
      // 不回答的题（dismissed，#1768）照旧在 asks 里，不算未回答
      const answered = Boolean(ask.answered) || ask.awaiting_confirm === true || ask.dismissed === true;
      if (!answered) count++;
    }
  }
  return count;
}

/**
 * 项目是否属于「待查看」（领队已回复、不用你回答）：
 * lead.needs_you 为真、lead.decide 为假、且没有未回答的题（openAskCountOf 为 0）。
 * 首页「领队回复」、countsOf().glance、待你决定页「待查看」共用这唯一判断。
 */
export function isGlanceProject(project: ActionProjectInput | null | undefined): boolean {
  const lead = project?.lead;
  if (!isRecord(lead)) return false;
  return lead.needs_you === true && !lead.decide && openAskCountOf(project) === 0;
}

/**
 * requests.rows 的一行是否算作「待办」（待你操作）：
 * group/state 是 waiting_owner（或旧值 pending），且挂的题既未开着（question_open），
 * 也未已答或撤回（question_answered）。
 */
export function isActionWaitingRow(row: {
  group?: string | null;
  state?: string | null;
  question_open?: boolean;
  question_answered?: boolean;
}): boolean {
  const isWaiting = row.group === 'waiting_owner' || row.state === 'waiting_owner';
  return isWaiting && row.question_open !== true && row.question_answered !== true;
}

/**
 * 单项目的待你操作项（待你决定页、左栏、首页三处同一份）：
 * 1. requests.rows 里 waiting_owner 且 question_open 与 question_answered 都不为 true 的项；
 * 2. 领队的「操作」要求（operate），当前项目无未回答提问时算；
 * 3. 发件箱里「不确定」的话（任何种类）和「未送达」的对话（#872 发送状态规则）；
 *    「未送达」的答案回到待你回答，由 countProjectAsking 数。
 * 后端 domain/catchup.py 有同一份，改时一起改
 */
export function projectActionEntries(project: ActionProjectInput | null | undefined): ProjectActionEntry[] {
  if (!project) return [];
  const out: ProjectActionEntry[] = [];
  const projectId = project.id || '';

  // 1. 从 requests.rows 统计 waiting_owner 且未挂开着的题也未答完题的项
  const requests = project.requests;
  const reqRows = isRecord(requests) ? requests.rows : undefined;
  if (Array.isArray(reqRows)) {
    for (const raw of reqRows) {
      if (!isRecord(raw)) continue;
      const row = readActionRow(raw);
      if (isActionWaitingRow(row)) {
        out.push({ source: 'row', inboxKey: `req:${row.id}`, at: row.said_at, row });
      }
    }
  }

  const lead = project.lead;
  const leadObj = isRecord(lead) ? lead : undefined;

  // 2. 若 lead 存在 operate 且当前项目无未回答提问
  const operate = leadObj?.operate;
  if (isRecord(operate)) {
    const text = typeof operate.text === 'string' ? operate.text.trim() : '';
    if (openAskCountOf(project) === 0 && text) {
      const said = typeof operate.said === 'string' ? operate.said : '';
      const at = typeof operate.at === 'string' ? operate.at : '';
      out.push({ source: 'operate', inboxKey: `operate:${projectId}`, at: at || null, operate: { text, said, at } });
    }
  }

  // 3. 发件箱条目的两种：不确定（任何种类）、未送达的对话
  const held = leadObj?.held;
  const heldItems = isRecord(held) ? held.items : undefined;
  if (Array.isArray(heldItems)) {
    for (const raw of heldItems) {
      if (!isRecord(raw)) continue;
      const item = readActionHeld(raw);
      if (item.status === 'uncertain' || (item.status === 'undelivered' && item.kind === 'chat')) {
        out.push({ source: 'held', inboxKey: `held:${item.id}`, at: item.created_at || item.status_at, held: item });
      }
    }
  }

  return out;
}

/** 从看板原始的一行里取出待你操作要用的几个字段 */
function readActionRow(raw: Record<string, unknown>): ActionRowInput {
  const str = (key: string): string | null => (typeof raw[key] === 'string' ? String(raw[key]) : null);
  return {
    id: typeof raw.id === 'string' ? raw.id : '',
    group: str('group'),
    state: str('state'),
    question_open: raw.question_open === true,
    question_answered: raw.question_answered === true,
    said: str('said'),
    said_at: str('said_at'),
    shown_title: str('shown_title'),
    shown_now: str('shown_now'),
    next: str('next'),
  };
}

/** 从看板原始的发件箱条目里取出待你操作要用的几个字段 */
function readActionHeld(raw: Record<string, unknown>): ActionHeldInput {
  const str = (key: string): string | null => (typeof raw[key] === 'string' ? String(raw[key]) : null);
  return {
    id: typeof raw.id === 'string' ? raw.id : '',
    kind: str('kind'),
    status: str('status'),
    text: str('text'),
    created_at: str('created_at'),
    status_at: str('status_at'),
  };
}

/**
 * 统计单项目的待你操作数（与 projectActionEntries 同一份来源，条数就是它的长度）
 */
export function countProjectAction(project: ActionProjectInput | null | undefined): number {
  return projectActionEntries(project).length;
}

/**
 * 单项目异常条目（进度模型里的「无人处理」；有人处理、已自动通知领队的不在里面）。
 * 工作台右栏「异常」列表、首页的同名列表都从这里取，条数就是 countProjectUnhandled 的数。
 */
export function unhandledAnomaliesOf(
  project: Parameters<typeof progressAnomalies>[0],
): AnomalyEntry[] {
  return project ? progressAnomalies(project).open : [];
}

/**
 * 单项目有人处理的异常条目（已自动通知领队等）：不计入无人处理，工作台折在无人处理列表下面。
 */
export function handledAnomaliesOf(
  project: Parameters<typeof progressAnomalies>[0],
): AnomalyEntry[] {
  return project ? progressAnomalies(project).handling : [];
}

/**
 * 单项目异常数：左栏「N 处异常」、首页「新增异常」、工作台标题与列表都从这里取（与 unhandledAnomaliesOf 同一份判定，#1492）。
 */
export function countProjectUnhandled(project: Project | null | undefined): number {
  return unhandledAnomaliesOf(project).length;
}

/**
 * 单项目的异常数：就是 countProjectUnhandled（#1492 前左栏另用一套数法，与标题对不上，已并为一份）。
 */
export function countProjectAnomalies(project: Project | null | undefined): number {
  return countProjectUnhandled(project);
}

/**
 * 单项目暂无工人的事项数：领队记为进行中、却没有工人在做（requests 的 stalled 段）。
 * 首页的「暂无工人」折起行和工作台右栏的同名行都从这里取。
 */
export function countProjectStalled(project: Project | null | undefined): number {
  return project ? progressRequests(project).segments.stalled.length : 0;
}

/**
 * 统计单项目你交代的事中未完成的条数。
 * 逐行统计 requests.rows：除了完成、不做、待领队确认的都算未完成（旧页面 owner-requests.js ownerReqUnfinished）；
 * 没有逐行数据时取 requests.counts。
 */
export function countProjectUnfinishedRequests(project: Project | null | undefined): number {
  if (!project) return 0;
  const rows = project.requests?.rows;
  if (Array.isArray(rows) && rows.length > 0) {
    return rows.filter((r) => !FINISHED_REQUEST_GROUPS.has(r.group || r.state)).length;
  }
  const counts = project.requests?.counts;
  if (counts) {
    return (
      (counts.doing || 0) +
      (counts.queued || 0) +
      (counts.waiting_owner || 0) +
      (counts.unplanned || 0)
    );
  }
  return 0;
}

/**
 * 提取项目工人列表
 */
export function getProjectWorkers(project: Project | null | undefined): Agent[] {
  if (!project) return [];
  if (Array.isArray(project.all_agents) && project.all_agents.length > 0) {
    return project.all_agents;
  }
  const rows = project.rows || [];
  return rows.filter(isAgent);
}

/**
 * 领队本人不算工人：角色是领队，或窗格就是项目领队的窗格。
 * 与项目页「工人」块（screens/project/workers/view.ts 的 isLeadAgent）同一条规则，
 * 「共 M 个」由这里算，工作台与项目页的数才对得上（#1303）。
 */
export function isLeadWorker(agent: Agent, project: Project): boolean {
  if (agent.role?.kind === 'lead') return true; // copy-ok: 角色标识符
  const leadPane = project.lead?.pane;
  return Boolean(leadPane) && agent.pane === leadPane;
}

/**
 * 工作台「工人」块与工人数共用的工人范围（#1492）：领队本人不算，其余不论有没有窗格都算。
 * 各去向组（model/progress 的 whereabouts）和「共 M 个」「N 个工作中」都从这份列表来。
 */
export function countedWorkersOf(project: Project): Agent[] {
  return getProjectWorkers(project).filter(
    (w) => !isLeadWorker(w, project) && w.name !== project.lead?.name,
  );
}

/**
 * 计算单项目工单进度计数与工单账本
 */
export function computeProjectCounts(
  project: Project,
  localPending?: Set<string> | string[],
): ProjectCounts {
  const projectId = project.id || '';
  const projectName = project.name || '';
  const asking = countProjectAsking(project, localPending);
  const action = countProjectAction(project);
  const decide = asking + action;
  const anomalies = countProjectAnomalies(project);

  // 工人数与「工作中」人数都按去向组算（#1492）：工作台「工人」块的各组就是这一份，「N 个工作中」等于「工作中」组的人数
  const placed = countedWorkersOf(project).map((w) => whereabouts(project, w).bucket);
  const totalWorkers = placed.length;
  const workingWorkers = placed.filter((b) => b === '工作中').length;

  // 账本与工单数
  let youIssues = project.glance?.you ?? 0;
  // 接力仍在跑的工单后台已计入 glance.doing（board.py：relay 在跑即 progress=working），这里不另补
  const doingIssues = project.glance?.doing ?? 0;
  let nobodyIssues = project.glance?.nobody ?? 0;
  let openIssues = project.glance?.open ?? (youIssues + doingIssues + nobodyIssues);
  let closedIssues = project.glance?.closed_7d ?? (Array.isArray(project.done_log) ? project.done_log.length : 0);

  // 统计未挂开单的独立工人 loose 条数 (B-part-counts-120)
  // loose 项只在 ProjectCounts 里单列并在账本等式后说明，不计入 openIssues 和 doingIssues
  let looseCount = 0;
  const loose = project.glance?.loose;
  if (Array.isArray(loose)) {
    for (const item of loose) {
      if (isRecord(item)) {
        looseCount++;
      }
    }
  }

  // 确保等式 open = you + doing + nobody 自洽
  if (openIssues < youIssues + doingIssues + nobodyIssues) {
    openIssues = youIssues + doingIssues + nobodyIssues;
  }

  const equation = formatGlanceEquation(openIssues, youIssues, doingIssues, nobodyIssues, looseCount);

  return {
    projectId,
    projectName,
    asking,
    action,
    decide,
    anomalies,
    workingWorkers,
    totalWorkers,
    openIssues,
    youIssues,
    doingIssues,
    nobodyIssues,
    closedIssues,
    looseCount,
    equation,
    unfinished: countProjectUnfinishedRequests(project),
    unhandled: countProjectUnhandled(project),
    stalled: countProjectStalled(project),
  };
}

/**
 * 全站唯一数数处（全站所有页面的数字均从本函数获取）
 * @param boardInput 看板主数据
 * @param localPending 本地暂存或倒计时中的回答 Key 集合
 */
export function countsOf(
  boardInput?: Board | null,
  localPending?: Set<string> | string[],
): BoardCounts {
  const emptyResult: BoardCounts = {
    asking: 0,
    action: 0,
    decide: 0,
    anomalies: 0,
    workingWorkers: 0,
    totalWorkers: 0,
    requests: 0,
    glance: 0,
    idle: 0,
    resourcesDecide: 0,
    since: 0,
    byProject: {},
  };

  if (!boardInput || !boardInput.board) {
    return emptyResult;
  }

  const board = boardInput.board;
  const projects = Array.isArray(board.projects) ? board.projects : [];

  // 1. 待你回答（全站唯一）
  const asking = countBoardAsking(boardInput, localPending);

  // 2. 待你操作与各项目统计
  let action = 0;
  let anomalies = 0;
  let workingWorkers = 0;
  let totalWorkers = 0;
  let requests = 0;
  let glance = 0;
  let since = 0;
  const byProject: Record<string, ProjectCounts> = {};

  for (const p of projects) {
    const pCounts = computeProjectCounts(p, localPending);
    byProject[p.id] = pCounts;

    action += pCounts.action;
    anomalies += pCounts.anomalies;
    workingWorkers += pCounts.workingWorkers;
    totalWorkers += pCounts.totalWorkers;

    // 你交代的事
    if (Array.isArray(p.requests?.rows)) {
      requests += p.requests.rows.length;
    }

    // 待查看事项
    if (isGlanceProject(p)) {
      glance++;
    }

    // 已完成事项
    if (Array.isArray(p.done_log)) {
      since += p.done_log.length;
    }
  }

  // 没有 agent 的工作区（空闲工作区卡片）
  const idle = Array.isArray(board.idle) ? board.idle.length : 0;
  // 存储清理的角标：后端给的待你决定项数，页面不自己数
  const decideRaw = boardInput.resources_decide;
  const resourcesDecide = typeof decideRaw === 'number' && Number.isFinite(decideRaw) && decideRaw > 0 ? decideRaw : 0;

  // 优先取精确聚合的数字，当 summary 中有全局警报且超过项目汇总时予以纳入
  const finalAnomalies = Math.max(anomalies, board.summary?.alerts ?? 0);
  const finalWorkingWorkers = workingWorkers;
  const finalDecide = asking + action;

  return {
    asking,
    action,
    decide: finalDecide,
    anomalies: finalAnomalies,
    workingWorkers: finalWorkingWorkers,
    totalWorkers,
    requests,
    glance,
    idle,
    resourcesDecide,
    since,
    byProject,
  };
}

/**
 * 一组项目行（你交代的事、任务清单）里还没处理掉的条数。
 * excluded 是本地已处理、仍挂着原位反馈的行 id，不计入；撤销后重新计入。
 * 画面「N 项」只经这里数。
 */
export function countUnfinishedItems(
  items: ReadonlyArray<{ id: string }> | null | undefined,
  excluded?: Set<string> | string[],
): number {
  if (!Array.isArray(items)) return 0;
  const skip = new Set(excluded ?? []);
  let count = 0;
  for (const item of items) {
    if (!skip.has(item.id)) count++;
  }
  return count;
}
