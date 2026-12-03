import type { Project } from '../../../api/types';
import type { WorkbenchActionItem } from './types';
import { handledSig } from '../../../parts/handled/handled';
import { isActionWaitingRow } from '../../../model/counts';

export function isRecord(val: unknown): val is Record<string, unknown> {
  return typeof val === 'object' && val !== null && !Array.isArray(val);
}

export function isProject(val: unknown): val is Project {
  return typeof val === 'object' && val !== null && 'id' in val;
}

export function readProp(obj: unknown, key: string): unknown {
  const raw: unknown = obj;
  if (isRecord(raw)) {
    return raw[key];
  }
  return undefined;
}

export function readString(obj: unknown, key: string): string | undefined {
  const val = readProp(obj, key);
  return typeof val === 'string' && val.trim() ? val.trim() : undefined;
}

/**
 * 这道题已经回答过（含「已回答、待领队确认」）：后台给的 `answered` 恒为 false，答过的题看 `awaiting_confirm`
 * （与 model/asks.ts 的 extractLeadAsks、左栏同一口径，B-part-answer-118，#1770）。
 */
export function isAnsweredAsk(ask: unknown): boolean {
  return Boolean(readProp(ask, 'answered')) || readProp(ask, 'awaiting_confirm') === true;
}

export function parseRawAsks(lead: unknown): unknown[] {
  const list: unknown[] = [];
  const report = readProp(lead, 'report');
  const reportAsks = readProp(report, 'asks');
  const held = readProp(lead, 'held');
  const heldItems = readProp(held, 'items');

  // 收集 held.items 中未送达的答案条目
  const undeliveredAnswers = new Map<string, unknown>();
  if (Array.isArray(heldItems)) {
    for (const h of heldItems) {
      if (readString(h, 'kind') === 'answer' && readString(h, 'status') === 'undelivered') {
        const qid = readString(h, 'question_id');
        if (qid) {
          undeliveredAnswers.set(qid, h);
        }
      }
    }
  }

  if (Array.isArray(reportAsks)) {
    for (const a of reportAsks) {
      const askId =
        readString(a, 'card_key') ??
        readString(a, 'ask_id') ??
        readString(a, 'id') ??
        readString(a, 'question') ??
        '';
      if (undeliveredAnswers.has(askId)) {
        // 未送达的答案回到待你回答
        undeliveredAnswers.delete(askId);
        if (isRecord(a)) {
          list.push({
            ...a,
            answered: false,
            // 答案没送到，这题回到待你回答，不再算「已回答、待领队确认」（与 countProjectAsking 同口径）
            awaiting_confirm: false,
            status: 'undelivered',
            confirm_status: 'undelivered',
          });
        } else {
          list.push(a);
        }
      } else {
        list.push(a);
      }
    }
  }

  // 领队记录里已回答过的问题：后台只给 question、answer、at（docs/contract/schemas/board/lead.json 的
  // answered_notes，来源 domain/ask_cards.py 的 split_answered_asks）；题号、选项这些它不给，就不读。
  const notes = readProp(lead, 'answered_notes');
  if (Array.isArray(notes)) {
    for (const n of notes) {
      const title = readString(n, 'question') ?? '';
      const answer = readString(n, 'answer') ?? '';
      const answeredAt = readString(n, 'at') ?? '';
      // 未送达的答案按题号认，题号读不到就按题面文字认（后台的回答记录只有题面）
      const undeliveredKey = [...undeliveredAnswers.keys()].find(
        (qid) => qid === title || (readString(undeliveredAnswers.get(qid), 'text') ?? '') === title,
      );
      const askId = undeliveredKey ?? title;

      if (undeliveredKey !== undefined) {
        undeliveredAnswers.delete(undeliveredKey);
        list.push({
          id: askId,
          ask_id: askId,
          card_key: askId,
          title,
          question: title,
          answered: false,
          status: 'undelivered',
          confirm_status: 'undelivered',
          sent_answer: answer,
          sent_at: answeredAt,
        });
      } else {
        list.push({
          id: askId,
          ask_id: askId,
          card_key: askId,
          title,
          question: title,
          answered: true,
          // 题卡按后台真实输出认「已回答待确认」：看 awaiting_confirm（#1091）
          awaiting_confirm: true,
          status: 'awaiting_lead',
          confirm_status: 'awaiting_lead',
          // 回答原文不抄到卡上：同一条记录的原话已经在对话上方「查看原话」里，卡上再写一遍，
          // 收起原文后答案仍常驻对话（B-project-239）
          sent_at: answeredAt,
        });
      }
    }
  }

  // 未送达且不在 asks/answered_notes 里的答案题
  for (const [qid, h] of undeliveredAnswers.entries()) {
    const text = readString(h, 'text') ?? qid;
    list.push({
      id: qid,
      ask_id: qid,
      card_key: qid,
      title: text,
      question: text,
      answered: false,
      status: 'undelivered',
      confirm_status: 'undelivered',
    });
  }

  return list;
}

export function parseActionRows(project: unknown): WorkbenchActionItem[] {
  const requests = readProp(project, 'requests');
  const reqRows = readProp(requests, 'rows');
  const items: WorkbenchActionItem[] = [];

  if (Array.isArray(reqRows)) {
    for (const r of reqRows) {
      if (!isRecord(r)) continue;
      if (isActionWaitingRow({
        group: readString(r, 'group'),
        state: readString(r, 'state'),
        question_open: readProp(r, 'question_open') === true,
        question_answered: readProp(r, 'question_answered') === true,
      })) {
        const id = readString(r, 'id') ?? `act-${items.length}`;
        const title =
          readString(r, 'shown_title') ??
          readString(r, 'title') ??
          '（没有标题）';

        const now = readString(r, 'shown_now') ?? readString(r, 'now');
        const next = readString(r, 'next');
        const waitingQuestion = readString(r, 'waiting_question');

        const since = readString(r, 'said_at') ?? null;

        items.push({
          id,
          // 键与特征同待你决定页（inbox 的 req:<行>，特征取 shown_title 与 shown_now）
          key: `req:${id}`,
          sig: handledSig(title, readString(r, 'shown_now')),
          handleable: true,
          title,
          now,
          next,
          waitingQuestion,
          since,
        });
      }
    }
  }

  const lead = readProp(project, 'lead'); // copy-ok: 数据来源字段值
  const dialog = readProp(lead, 'dialog');
  const dialogOptions = readProp(dialog, 'options');
  const hasDialog = Boolean(
    readString(dialog, 'question') &&
    readString(dialog, 'tool_id') &&
    Array.isArray(dialogOptions) &&
    dialogOptions.length > 0,
  );

  const report = readProp(lead, 'report');
  const asks = readProp(report, 'asks');
  let openAskCount = hasDialog ? 1 : 0;
  if (Array.isArray(asks)) {
    for (const a of asks) {
      // 已答待确认、不回答的题不算未回答（与 model/counts.ts 的 openAskCountOf 同口径，#1770）
      if (!isAnsweredAsk(a) && readProp(a, 'dismissed') !== true) {
        openAskCount++;
      }
    }
  }

  const operate = readProp(lead, 'operate');
  const operateText = readString(operate, 'text');
  const projectId = readString(project, 'id') ?? '';

  if (openAskCount === 0 && operateText) {
    // 现状与标题一字不差时不再写第二遍（#1508）
    const operateSaid = readString(operate, 'said');
    const operateNow = operateSaid && operateSaid !== operateText ? operateSaid : undefined;
    // 领队说这件事的时刻（operate.at）：有值时卡按它排进对话，不再排在最旧处（#2600）；后台不知道时给空串，照旧不带时刻
    const operateAt = readString(operate, 'at');
    items.push({
      id: `lead-op-${projectId}`,
      key: `operate:${projectId}`,
      sig: handledSig(operateText, operateNow),
      handleable: true,
      title: operateText,
      now: operateNow,
      since: operateAt ?? null,
    });
  }

  const held = readProp(lead, 'held');
  const heldItems = readProp(held, 'items');
  if (Array.isArray(heldItems)) {
    for (const item of heldItems) {
      if (!isRecord(item)) continue;
      const status = readString(item, 'status');
      const kind = readString(item, 'kind');
      if (status === 'uncertain' || (status === 'undelivered' && kind === 'chat')) {
        const id = readString(item, 'id') ?? `held-${items.length}`;
        const text = readString(item, 'text') ?? (status === 'uncertain' ? '不确定' : '未送达的对话');
        // 不确定与未送达不能写成同一句：不确定的话可能已经到了，原因照 docs/design/rules.md 的发件箱表
        const statusDesc =
          status === 'uncertain'
            ? '不确定 · 这句话可能没送到' // copy-ok: 契约规定的原因文字
            : '未送达 · 这句话没送到'; // copy-ok: 契约规定的原因文字
        const since = readString(item, 'created_at') ?? readString(item, 'status_at') ?? null;
        items.push({
          id,
          key: `held:${id}`,
          sig: handledSig(text),
          // 发件箱的话没有「已处理」，走发件箱自己的按钮（待你决定页同口径，#1425）
          handleable: false,
          title: text,
          now: statusDesc,
          since,
        });
      }
    }
  }

  return items;
}
