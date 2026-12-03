import type { Board, Project, Lead } from '../api/gen/board';
import { projectActionEntries, type ProjectActionEntry } from './counts';

export interface NormalizedAsk {
  id: string;
  askId: string;
  question: string;
  title?: string;
  options: string[];
  recommend?: string;
  recommendedIndex?: number | null;
  fromAt?: string | null;
  answered: boolean;
  kind?: 'choice' | 'input' | 'task';
  projectId?: string;
  projectName?: string;
  leadPane?: string;
  dialog?: boolean;
}

function isRecord(val: unknown): val is Record<string, unknown> {
  return typeof val === 'object' && val !== null;
}

/**
 * 将后台可能为对象或字符串的选项统一为字符串数组
 */
function extractOptions(options?: unknown[]): string[] {
  if (!Array.isArray(options)) return [];
  const res: string[] = [];
  for (const opt of options) {
    if (typeof opt === 'string') {
      res.push(opt);
    } else if (isRecord(opt)) {
      const label = opt['label'];
      const reply = opt['reply'];
      if (typeof label === 'string') {
        res.push(label);
      } else if (typeof reply === 'string') {
        res.push(reply);
      }
    }
  }
  return res;
}

/**
 * 从单个领队对象中提取提问卡片与对话框题目列表（纯函数）
 */
export function extractLeadAsks(
  lead: Lead | null | undefined,
  project?: Project | null,
): NormalizedAsk[] {
  if (!lead) return [];
  const out: NormalizedAsk[] = [];
  const leadPane = lead.pane || '';
  const projectId = project?.id;
  const projectName = project?.name;

  // 1. 对话框题
  const dialog = lead.dialog;
  if (
    dialog &&
    typeof dialog.question === 'string' &&
    dialog.question.trim() &&
    typeof dialog.tool_id === 'string' &&
    dialog.tool_id.trim() &&
    Array.isArray(dialog.options) &&
    dialog.options.length > 0
  ) {
    const dialogOptions = dialog.options.map((opt) => opt.label || '').filter(Boolean);
    out.push({
      id: `dialog:${leadPane}:${dialog.tool_id}`,
      askId: dialog.tool_id,
      question: dialog.question.trim(),
      title: dialog.question.trim(),
      options: dialogOptions,
      answered: false,
      projectId,
      projectName,
      leadPane,
      dialog: true,
    });
  }

  // 2. 领队报告中的提问列表
  const asks = lead.report?.asks;
  if (Array.isArray(asks)) {
    for (const ask of asks) {
      if (!ask || typeof ask !== 'object') continue;
      const questionText = String(ask.question || '').trim();
      if (!questionText) continue;

      const askId = String(ask.ask_id || ask.card_key || questionText);
      const uniqueId = `ask:${leadPane}:${askId}`;
      const options = extractOptions(ask.options);

      let recommendedIndex: number | null = null;
      if (typeof ask.recommended === 'number') {
        recommendedIndex = ask.recommended;
      }

      out.push({
        id: uniqueId,
        askId,
        question: questionText,
        title: questionText,
        options,
        recommend: typeof ask.recommend === 'string' ? ask.recommend : undefined,
        recommendedIndex,
        fromAt: typeof ask.from_at === 'string' ? ask.from_at : null,
        // 「已回答、待领队确认」（awaiting_confirm）不计待答；契约里 answered 恒为 false，页面按 awaiting_confirm 认（B-part-answer-118，board-api.md）。
        // 选了不回答的题（dismissed，#1768）照旧在 asks 里，同样不计待答
        answered: Boolean(ask.answered) || ask.awaiting_confirm === true || ask.dismissed === true,
        kind: ask.kind,
        projectId,
        projectName,
        leadPane,
        dialog: false,
      });
    }
  }

  return out;
}

/**
 * 提取项目下所有提问
 */
export function extractProjectAsks(project: Project | null | undefined): NormalizedAsk[] {
  if (!project) return [];
  return extractLeadAsks(project.lead, project);
}

/**
 * 提取全看板所有未回答提问
 */
export function extractBoardOpenAsks(
  board: Board | null | undefined,
  localPending?: Set<string> | string[],
): NormalizedAsk[] {
  if (!board || !board.board || !Array.isArray(board.board.projects)) return [];
  const pendingSet = localPending instanceof Set ? localPending : new Set(localPending || []);
  const all: NormalizedAsk[] = [];

  for (const project of board.board.projects) {
    const asks = extractProjectAsks(project);
    for (const ask of asks) {
      if (!ask.answered && !pendingSet.has(ask.id) && !pendingSet.has(ask.askId)) {
        all.push(ask);
      }
    }
  }

  return all;
}

/**
 * 发件箱里「未送达」的答案：题目回到待你回答（#872 发送状态规则）。
 * 同一道题只算一条；题目已作为未回答提问出现在领队报告里的，不重复算。
 * 后端 domain/catchup.py 有同一份，改时一起改
 */
function countUndeliveredAnswers(
  project: Project | null | undefined,
  pendingSet: Set<string>,
): number {
  const items = project?.lead?.held?.items;
  if (!Array.isArray(items) || items.length === 0) return 0;
  const openAskIds = new Set(
    extractProjectAsks(project)
      .filter((ask) => !ask.answered)
      .map((ask) => ask.askId),
  );
  const counted = new Set<string>();
  for (const item of items) {
    if (item.kind !== 'answer' || item.status !== 'undelivered') continue;
    const qid = item.question_id;
    if (!qid || openAskIds.has(qid) || pendingSet.has(qid)) continue;
    counted.add(qid);
  }
  return counted.size;
}

/**
 * 统计全站待回答问题总数（全站唯一）
 */
export function countBoardAsking(
  board: Board | null | undefined,
  localPending?: Set<string> | string[],
): number {
  const pendingSet = localPending instanceof Set ? localPending : new Set(localPending || []);
  const projects = board?.board?.projects;
  const undelivered = Array.isArray(projects)
    ? projects.reduce((sum, p) => sum + countUndeliveredAnswers(p, pendingSet), 0)
    : 0;
  return extractBoardOpenAsks(board, localPending).length + undelivered;
}

/**
 * 统计单项目待回答问题总数
 */
export function countProjectAsking(
  project: Project | null | undefined,
  localPending?: Set<string> | string[],
): number {
  if (!project) return 0;
  const pendingSet = localPending instanceof Set ? localPending : new Set(localPending || []);
  const asks = extractProjectAsks(project);
  const open = asks.filter((ask) => !ask.answered && !pendingSet.has(ask.id) && !pendingSet.has(ask.askId)).length;
  return open + countUndeliveredAnswers(project, pendingSet);
}

/** 本机「已处理」记录只需带特征串即可比对（与 parts/handled/handled.ts 的 HandledRecord 同构） */
export interface HandledRecordLike {
  readonly sig: string;
}

/** 待操作条目的特征串（标题加现状，与 parts/handled/handled.ts 的 handledSig 同口径） */
function actionHandledSig(title: string, now?: string): string {
  return `${title.trim()}\u0000${(now ?? '').trim()}`;
}

/**
 * 判断一条待你操作是否已在本机点过「已处理」且内容未变；
 * 发件箱条目没有本机「已处理」（去留由后台状态决定）。
 */
export function isActionEntryHandled(
  entry: ProjectActionEntry,
  handled?: ReadonlyMap<string, HandledRecordLike>,
): boolean {
  if (!handled || handled.size === 0 || entry.source === 'held') return false;
  const rec = handled.get(entry.inboxKey);
  if (!rec) return false;
  if (entry.source === 'row') {
    const title = (entry.row.shown_title || '（没有标题）').trim();
    return rec.sig === actionHandledSig(title, entry.row.shown_now || undefined);
  }
  const title = entry.operate.text.trim();
  const said = entry.operate.said.trim();
  return rec.sig === actionHandledSig(title, said && said !== title ? said : undefined);
}

/**
 * 待你决定总项数（待回答题数 + 未处理待操作数）：
 * 手机底部导航「待你决定」徽标、首页「待你处理 N」、待你决定页组标题共用同一算法（#2396）。
 */
export function countTodoItems(askingCount: number, openActionCount: number): number {
  return askingCount + openActionCount;
}

/**
 * 统计全看板「待你决定」总数（待回答题数 + 扣掉本机已处理后的待操作数）。
 * 手机底部导航「待你决定」徽标与待你决定页组标题共用。
 */
export function countBoardTodo(
  board: Board | null | undefined,
  handled?: ReadonlyMap<string, HandledRecordLike>,
  localPending?: Set<string> | string[],
): number {
  const projects = board?.board?.projects;
  let openActions = 0;
  if (Array.isArray(projects)) {
    for (const p of projects) {
      for (const entry of projectActionEntries(p)) {
        if (!isActionEntryHandled(entry, handled)) openActions++;
      }
    }
  }
  return countTodoItems(countBoardAsking(board, localPending), openActions);
}
