/**
 * 待你决定数据提取与模型转换（纯函数）
 *
 * 规范：照 docs/design/inbox.md：
 * - 事项分为待你回答（问题）、待你操作（交办未覆盖项/操作请求）、待查看、搁置。
 * - 全部数字均源自 model/counts.ts 的 countsOf。
 * - 等待时长只由事项自己的时刻算（问题 from_at、你交代的事 said_at、发件箱条目 created_at），
 *   不借领队窗格的 lead.for_seconds（#1253）；没有时刻就只写项目名。
 * - 不变式：除 as const 外没有类型断言。文件不超过 400 行。
 */

import type { Board, Lead, Project } from '../../api/gen/board';
import { projectActionEntries, type BoardCounts, type ProjectActionEntry } from '../../model/counts';
import { handledSig, handledAtFor, type HandledRecord } from '../../parts/handled/handled';
import type { AnsweredItem, DismissedItem } from '../../parts/answered/AnsweredSection';
import { extractProjectAsks } from '../../model/asks';
import { waitedSinceText } from '../../parts/words/duration';
import {
  isRecord,
  strField,
  boolField,
} from './inboxFields';

export {
  type InboxGlanceItem,
  extractInboxGlances,
  extractInboxShelved,
} from './inboxGlance';

/** 待你决定一行的状态标签：词与颜色同左栏（待你回答、待办用红，送达异常用琥珀） */
export interface InboxRowStatus {
  word: string;
  tone: 'red' | 'amber';
}

const ASKING_STATUS: InboxRowStatus = { word: '待你回答', tone: 'red' };
const TODO_STATUS: InboxRowStatus = { word: '待办', tone: 'red' };
const DELIVERY_STATUS: InboxRowStatus = { word: '送达异常', tone: 'amber' };

export interface InboxQuestionItem {
  key: string;
  kind: 'question';
  status: InboxRowStatus;
  projectId: string;
  projectName: string;
  title: string;
  what: string;
  brief?: string;
  lead?: Lead | null;
  pane: string;
  dialog?: unknown;
  ask?: unknown;
  order: number;
  waited?: string;
  since?: string | null;
  /** 刚在焦点卡上选了不回答（后台 dismissed，#1768）：卡留在原位写「不回答 · 恢复」，不进清单行 */
  dismissed?: boolean;
}

export interface InboxActionItem {
  key: string;
  kind: 'action';
  status: InboxRowStatus;
  projectId: string;
  projectName: string;
  title: string;
  what: string;
  brief?: string;
  now?: string;
  next?: string;
  since?: string | null;
  waited?: string;
  lead?: Lead | null;
  handledAt?: string | null;
  order: number;
  said?: string;
  /** 领队窗格；「已处理」之类要认领队时用 */
  pane?: string;
  /** 发件箱条目的原样对象：不确定、未送达的话用发件箱的三个按钮，不走「已处理」（#1425） */
  held?: unknown;
}

// 「已处理」的记法与特征共用 parts/handled（待你决定页与工作台同一份）
export { handledSig, type HandledRecord } from '../../parts/handled/handled';

export type InboxItem = InboxQuestionItem | InboxActionItem;

/**
 * 待你回答的题。keepKey 是焦点卡那一项：它被选了不回答（dismissed）时照旧留着，卡在原位写「不回答 · 恢复」（#1768）；
 * 别的不回答的题不列，只在页底「不回答的问题」里。
 */
export function extractInboxQuestions(
  boardInput?: Board | null,
  localPending?: Set<string>,
  keepKey?: string | null,
): InboxQuestionItem[] {
  if (!boardInput || !boardInput.board || !Array.isArray(boardInput.board.projects)) {
    return [];
  }
  const pending = localPending ?? new Set<string>();
  const out: InboxQuestionItem[] = [];
  let order = 1;

  for (const p of boardInput.board.projects) {
    const lead = p.lead;
    if (!lead) continue;
    const pane = lead.pane || '';
    const projectId = p.id || '';
    const projectName = p.name || p.label || '未命名项目';

    // 1. 对话框题
    const dialog = lead.dialog;
    // 与 model/asks.ts 同口径：对话框题还要求有选项，没有选项的不计待回答
    if (dialog && typeof dialog.question === 'string' && dialog.question.trim() && typeof dialog.tool_id === 'string' && dialog.tool_id.trim()
      && Array.isArray(dialog.options) && dialog.options.length > 0) {
      const qKey = `dialog:${pane}:${dialog.tool_id}`;
      if (!pending.has(qKey)) {
        out.push({
          key: qKey, kind: 'question', status: ASKING_STATUS, projectId, projectName, title: dialog.question.trim(),
          what: dialog.question.trim(), brief: lead.brief || undefined, lead, pane, dialog,
          // 对话框题契约里没有提问时刻：只写项目名，不写时长（docs/design/home.md 第 1 节）
          order: order++, waited: '', since: null,
        });
      }
    }

    // 2. 领队报告中的提问
    const asks = lead.report?.asks;
    // 未回答的题与 model/asks.ts 同口径；「已回答、待领队确认」（awaiting_confirm）不算待回答
    const openAskIds = new Set(extractProjectAsks(p).filter((a) => !a.answered).map((a) => a.askId));
    if (Array.isArray(asks)) {
      for (const ask of asks) {
        if (!isRecord(ask)) continue;
        const qText = (strField(ask, 'question') || '').trim();
        if (!qText) continue;
        const askId = strField(ask, 'ask_id') || strField(ask, 'card_key') || qText;
        const qKey = `ask:${pane}:${askId}`;
        const isAnswered = boolField(ask, 'answered') || boolField(ask, 'awaiting_confirm');
        const isDismissed = boolField(ask, 'dismissed');
        if (!isAnswered && isDismissed && qKey === keepKey) {
          out.push({
            key: qKey, kind: 'question', projectId, projectName, title: qText, what: qText,
            brief: lead.brief || undefined, lead, pane, ask, status: ASKING_STATUS, order: 0, dismissed: true,
          });
        } else if (!isAnswered) {
          if (!isDismissed && !pending.has(qKey) && !pending.has(askId)) {
            const fromAt = strField(ask, 'from_at');
            out.push({
              key: qKey, kind: 'question', projectId, projectName, title: qText, what: qText,
              brief: lead.brief || undefined, lead, pane, ask, status: ASKING_STATUS, order: order++,
              waited: waitedSinceText(fromAt), since: fromAt,
            });
          }
        }
      }
    }

    // 3. 发件箱里「未送达」的答案：回到待你回答（与 model/asks.ts countUndeliveredAnswers 同口径）
    const heldItems = lead.held?.items;
    if (Array.isArray(heldItems)) {
      const countedUndelivered = new Set<string>();
      for (const item of heldItems) {
        if (!isRecord(item)) continue;
        if (strField(item, 'kind') !== 'answer' || strField(item, 'status') !== 'undelivered') continue;
        const qid = strField(item, 'question_id');
        const qKey = `ask:${pane}:${qid || order}`;
        if (!qid || openAskIds.has(qid) || pending.has(qid) || pending.has(qKey) || countedUndelivered.has(qid)) {
          continue;
        }
        countedUndelivered.add(qid);

        const matchedAsk = Array.isArray(asks)
          ? asks.find((a) => isRecord(a) && (strField(a, 'ask_id') === qid || strField(a, 'card_key') === qid))
          : undefined;
        const qText = matchedAsk && isRecord(matchedAsk)
          ? (strField(matchedAsk, 'question') || qid).trim()
          : (strField(item, 'text') || qid).trim();

        out.push({
          key: qKey, kind: 'question', projectId, projectName, title: qText, what: qText,
          brief: lead.brief || undefined, lead, pane, status: ASKING_STATUS,
          ask: matchedAsk && isRecord(matchedAsk)
            ? { ...matchedAsk, answered: false, held: true }
            : { question: qText, ask_id: qid, answered: false, held: true, options: [] },
          // 没有送到的那一条自己的时刻（发件箱条目的 created_at），没有就只写项目名
          order: order++, waited: waitedSinceText(strField(item, 'created_at')), since: null,
        });
      }
    }
  }

  return out;
}

type HandledAtLookup = (key: string, title: string, now?: string) => string | null;

function rawIdFromKey(inboxKey: string, prefix: string, fallback: string): string {
  return inboxKey.startsWith(prefix) ? inboxKey.slice(prefix.length) : fallback;
}

function findRawById(items: unknown, id: string): Record<string, unknown> | undefined {
  if (!Array.isArray(items) || !id) return undefined;
  for (const item of items) {
    if (isRecord(item) && strField(item, 'id') === id) return item;
  }
  return undefined;
}

function toInboxActionItem(
  entry: ProjectActionEntry,
  project: Project,
  order: number,
  handledAtOf: HandledAtLookup,
): InboxActionItem {
  const projectId = project.id || '';
  const projectName = project.name || project.label || '未命名项目';
  const lead = project.lead;
  const pane = lead?.pane || '';
  const key = entry.inboxKey;

  if (entry.source === 'row') {
    const rawRow = findRawById(project.requests?.rows, rawIdFromKey(key, 'req:', entry.row.id));
    const shownTitle = rawRow ? strField(rawRow, 'shown_title') : entry.row.shown_title;
    const fallbackTitle = rawRow ? strField(rawRow, 'title') : null;
    const title = (shownTitle || fallbackTitle || '（没有标题）').trim();
    const now = (rawRow ? strField(rawRow, 'shown_now') : entry.row.shown_now) || undefined;
    const next = (rawRow ? strField(rawRow, 'next') : entry.row.next) || undefined;
    const since = rawRow ? strField(rawRow, 'said_at') : entry.row.said_at || null;
    return {
      key,
      kind: 'action',
      projectId,
      projectName,
      title,
      what: title,
      now,
      next,
      since,
      // 你交代的事按它自己说的时刻算（requests.rows[].said_at）；契约里没有 for_seconds
      waited: waitedSinceText(since),
      lead,
      handledAt: handledAtOf(key, title, now),
      pane,
      status: TODO_STATUS,
      order,
    };
  }

  if (entry.source === 'operate') {
    const title = entry.operate.text.trim();
    // 现状与标题一字不差时不再写第二遍（#1508）：卡片正文只放不同的现状
    const said = entry.operate.said.trim();
    const now = said && said !== title ? said : undefined;
    return {
      key,
      kind: 'action',
      projectId,
      projectName,
      title,
      what: title,
      now,
      said: now,
      since: null,
      // 领队请你动手的这一刻（lead.operate.at）；没有就只写项目名
      waited: waitedSinceText(entry.operate.at),
      lead,
      handledAt: handledAtOf(key, title, now),
      pane,
      status: TODO_STATUS,
      order,
    };
  }

  const rawHeld = findRawById(lead?.held?.items, rawIdFromKey(key, 'held:', entry.held.id));
  const status = (rawHeld ? strField(rawHeld, 'status') : entry.held.status) || '';
  const text = (rawHeld ? strField(rawHeld, 'text') : entry.held.text) || '';
  const createdAt = rawHeld ? strField(rawHeld, 'created_at') : entry.held.created_at || null;
  const title = status === 'uncertain' ? '这句话可能没送到' : '这句话没送到'; // copy-ok: 契约规定的原因文字
  return {
    key,
    kind: 'action',
    projectId,
    projectName,
    title,
    what: title,
    now: text || undefined,
    said: text || undefined,
    since: createdAt,
    // 发件箱条目自己的时刻（held.items[].created_at），不借领队窗格的时长
    waited: waitedSinceText(createdAt),
    lead,
    // 发件箱的话没有「已处理」：三个按钮走发件箱，由后台状态决定这张卡还在不在（#1425）
    handledAt: null,
    pane,
    status: DELIVERY_STATUS,
    held: rawHeld ?? entry.held,
    order,
  };
}

/**
 * 待你操作项列表：直接调 model/counts.ts 的 projectActionEntries，只在它的结果上补充页面字段，
 * 不再自己判断哪些算待你操作（#2472）。
 */
export function extractInboxActions(
  boardInput?: Board | null,
  handledMap?: ReadonlyMap<string, HandledRecord>,
): InboxActionItem[] {
  if (!boardInput || !boardInput.board || !Array.isArray(boardInput.board.projects)) {
    return [];
  }
  const handledAtOf: HandledAtLookup = (key, title, now) =>
    handledMap ? handledAtFor(handledMap, key, handledSig(title, now)) : null;
  const out: InboxActionItem[] = [];
  const seen = new Set<string>();
  let order = 1;

  for (const p of boardInput.board.projects) {
    for (const entry of projectActionEntries(p)) {
      if (seen.has(entry.inboxKey)) continue;
      seen.add(entry.inboxKey);
      out.push(toInboxActionItem(entry, p, order++, handledAtOf));
    }
  }

  return out;
}

/**
 * 待办里还没在这台浏览器点「已处理」的那些（#2089）。页头的「M 项待操作」、详情底部的「第 i 项待办，共 M 项」、
 * 列表里哪些行算待办，都从这一个函数数，不各算各的；点过「已处理」的在列表里写「已处理 · 时刻」。
 */
export function openInboxActions(actions: readonly InboxActionItem[]): InboxActionItem[] {
  return actions.filter((a) => !a.handledAt);
}

export function extractInboxAnsweredAndDismissed(
  boardInput?: Board | null,
): { answered: AnsweredItem[]; dismissed: DismissedItem[] } {
  const answered: AnsweredItem[] = [];
  const dismissed: DismissedItem[] = [];
  if (!boardInput || !boardInput.board || !Array.isArray(boardInput.board.projects)) {
    return { answered, dismissed };
  }

  for (const p of boardInput.board.projects) {
    const lead = p.lead;
    const asks = lead?.report?.asks;
    if (Array.isArray(asks)) {
      for (const ask of asks) {
        if (!isRecord(ask)) continue;
        const qText = (strField(ask, 'question') || '').trim();
        const askId = strField(ask, 'ask_id') || strField(ask, 'card_key') || qText;
        // 已回答待领队确认：后台真实输出是 awaiting_confirm、sent_answer、sent_at（answered 恒为 false，#1768）
        if (boolField(ask, 'answered') || boolField(ask, 'awaiting_confirm')) {
          answered.push({
            id: askId,
            question: qText,
            answer: strField(ask, 'sent_answer') || strField(ask, 'answer') || strField(ask, 'answer_text') || '已完成',
            at: strField(ask, 'sent_at') || strField(ask, 'answered_at'),
            phase: 'awaiting-lead',
            deliveredAt: strField(ask, 'delivered_at') || strField(ask, 'sent_at'),
            canNudge: true,
          });
        } else if (boolField(ask, 'dismissed')) {
          dismissed.push({
            id: askId,
            question: qText,
            at: strField(ask, 'dismissed_at'),
          });
        }
      }
    }
  }

  return { answered, dismissed };
}

export function formatInboxSubtitle(counts: BoardCounts): string {
  const { asking: q, action: m, glance: g } = counts;
  if (q > 0 && m > 0) return `${q} 个问题待回答 · ${m} 项待操作`;
  if (q > 0) return `${q} 个问题待回答`;
  if (m > 0) return `暂无待你回答的问题 · ${m} 项待操作`;
  if (g > 0) return '暂无待你回答的问题'; // #1571：数的是待查看，不能说「暂无待你决定的事项」
  return '暂无待处理事项';
}

export function resolveFocusedKey(
  items: readonly InboxItem[],
  target?: string | null,
  currentKey?: string | null,
): string | null {
  if (items.length === 0) return null;
  if (target) {
    const cleanTarget = target.startsWith('task:') ? target.slice(5) : target;
    const hit = items.find(
      (it) =>
        it.key === target ||
        it.key === cleanTarget ||
        it.key === `req:${cleanTarget}` ||
        it.key.endsWith(`:${cleanTarget}`) ||
        it.projectId === target ||
        it.projectId === cleanTarget ||
        ('pane' in it && it.pane === target) ||
        it.key.endsWith(`:${target}`),
    );
    if (hit) return hit.key;
  }
  if (currentKey) {
    const hit = items.find((it) => it.key === currentKey);
    if (hit) return hit.key;
  }
  return items[0]?.key ?? null;
}
