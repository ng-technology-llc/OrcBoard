/**
 * 手机对话页的答题卡取数：从看板的领队对象里分出「待你回答」和「已结算」两组。
 *
 * 待你回答的收在发送框上方的提醒条里（默认收起，点开才展开一条），已结算的（已回答待确认、不回答、
 * 发送中）放进对话时间线按题的时刻原位显示（#2279）。判据和 1440 的答题卡块同一份：
 * 题目来自 lead.report.asks 与 lead.dialog，未回答用 awaiting_confirm（后台 answered 恒为 false，
 * 见 domain/ask_cards.py），未送达的答案回到待你回答。
 * 不另起一套读数：parseRawAsks 是 1440 那块用的同一个函数。
 */

import type { Lead } from '../../../api/types';
import { parseRawAsks, readProp, readString } from '../cards/parseData';
import type { WaitingCard } from '../cards/types';

function str(obj: unknown, key: string): string | undefined {
  return readString(obj, key);
}

/** 一条题卡的编号：card_key / ask_id / id / 题目，和 1440 的取法一致 */
function askKey(ask: unknown, fallback: string): string {
  return (
    str(ask, 'card_key') ??
    str(ask, 'ask_id') ??
    str(ask, 'id') ??
    str(ask, 'question') ??
    fallback
  );
}

function askTitle(ask: unknown): string {
  return str(ask, 'question') ?? str(ask, 'title') ?? '（没有标题）';
}

/** 这道题还算「待你回答」：没答过、也没在等领队确认，也没选不回答（dismissed，#1768：不回答的题在原位写「不回答 · 恢复」） */
function isOpenAsk(ask: unknown): boolean {
  if (readProp(ask, 'answered') === true) return false;
  if (readProp(ask, 'awaiting_confirm') === true) return false;
  if (readProp(ask, 'dismissed') === true) return false;
  return true;
}

export interface PhoneCards {
  /** 待你回答：dialog 在前，其余按 asks 的顺序 */
  open: WaitingCard[];
  /** 已结算：放进时间线按时刻显示 */
  settled: WaitingCard[];
  /** 待你回答的数字，写进提醒条的「待你回答 N」 */
  asking: number;
}

function atRank(at: string | null | undefined): number {
  if (!at) return Number.POSITIVE_INFINITY;
  const ms = Date.parse(at);
  return Number.isNaN(ms) ? Number.POSITIVE_INFINITY : ms;
}

/**
 * 领队对象 → 两组卡。prefix 用 asking（和 1440 的提醒条同一个数），order 是待答卡里的第几个。
 */
export function phoneCards(lead: NonNullable<Lead>): PhoneCards {
  const rawAsks = parseRawAsks(lead);

  const openRaw: unknown[] = [];
  const settledRaw: unknown[] = [];
  for (const ask of rawAsks) {
    if (isOpenAsk(ask)) openRaw.push(ask);
    else settledRaw.push(ask);
  }

  const dialog = readProp(lead, 'dialog');
  const dialogQuestion = str(dialog, 'question');
  const dialogToolId = str(dialog, 'tool_id');
  const hasDialog = Boolean(dialogQuestion && dialogToolId);

  const asking = openRaw.length + (hasDialog ? 1 : 0);

  const open: WaitingCard[] = [];
  let order = 1;
  if (hasDialog) {
    open.push({
      kind: 'dialog',
      key: `dialog:${dialogToolId}`,
      title: dialogQuestion ?? '（没有标题）',
      prefix: `待你回答 ${asking}`,
      dialog,
      order: order++,
    });
  }
  for (const ask of openRaw) {
    const key = askKey(ask, `ask-${order}`);
    open.push({
      kind: 'ask',
      key: `ask:${key}`,
      title: askTitle(ask),
      prefix: `待你回答 ${asking}`,
      ask,
      order: order++,
    });
  }

  const settled: WaitingCard[] = settledRaw
    .map((ask): WaitingCard => {
      const key = askKey(ask, 'settled');
      return {
        kind: 'ask',
        key: `ask:${key}`,
        title: askTitle(ask),
        prefix: readProp(ask, 'dismissed') === true ? '不回答' : '已回答',
        ask,
        at: str(ask, 'from_at') ?? null,
      };
    })
    .sort((a, b) => {
      const ra = atRank(a.at);
      const rb = atRank(b.at);
      return ra === rb ? 0 : ra < rb ? -1 : 1;
    });

  return { open, settled, asking };
}
