/**
 * 把读到的记录、本机刚发的话、发件箱里还没送到的话排成消息部件要的列表。
 * 谁靠哪边、状态词是什么都在这里定；样子归消息部件。不变式：没有类型断言（as const 除外）。
 */

import type { ReactNode } from 'react';
import type { MessageAction, MessageItem, MessageStatus } from '../../../../parts/messages';
import type { OutboxItem } from '../../../../api/types';
import type { LeadStreamSegment } from '../../../../api/stream';
import { atMs, formatTime, isWatchNote, ownerWords, sameWords, streamReplaced } from './chat';
import type { ChatLine } from './chat';
import type { LocalSend } from './sendStore';
import { LeadBody, OwnerBody } from './Bodies';
import { ReplyView } from './ReplyView';
import { WatchNote } from './WatchNote';
import { HeldRow } from '../held/HeldRow';

/** 消息部件会把整条记录展开传给每条消息，所以多带一个 children 它照单收下 */
export interface RichItem extends MessageItem {
  children?: ReactNode;
  className?: string;
}

export const DIVIDER_ID = 'new-messages';

export interface BuildInput {
  lines: readonly ChatLine[];
  /** 从第几条记录起显示（更早的收在折叠行里） */
  from: number;
  /** 「以下为新消息」放在第几条记录之前；null 不画 */
  dividerIndex: number | null;
  locals: readonly LocalSend[];
  held: readonly OutboxItem[];
  /** 领队正忙或在等按键：「等领队空闲」的话才留在对话里；领队空闲时它马上就放行，不排在对话里 */
  leadBusy: boolean;
  /** 领队有提问等着你：最后一条领队消息带 wbt-asking 标记（不画线，#1648） */
  asking: boolean;
  /** 断线：会失败的动作（「重试」）停用 */
  offline: boolean;
  /** 手机对话：还在等领队空闲的待送达行上带「改」「撤」（HeldRow，接口同 1440 的发件箱块）；桌面不传，行为不变 */
  heldEditable?: boolean;
  /** 领队在等终端里按键：没有输入框可回，消息上不带「回复」 */
  blocked: boolean;
  onReply: (id: string, text: string) => void;
  onJump: (quote: string, trigger: HTMLElement) => void;
  onRetry: (id: string) => void;
  /** 发件箱里没送到的话「再发一次」（POST /api/outbox-retry） */
  onRetryHeld: (id: string) => void;
  /** 发件箱里「重试」失败的那几条：按发件箱条目 id 记后台给的原因，这一条就地写「未发出：原因」（#2471）；不传就没有 */
  heldErrors?: Readonly<Record<string, string>>;
  onTakeBack: (id: string) => void;
  /**
   * 按题的时刻插进对话里的卡（#697、#1197）：`at` 是题的时刻，`node` 是画它的节点。
   * 卡出现在领队提这道题的那个时间点上，之后的消息排在它下面。
   */
  cards?: readonly TimelineCard[];
  /**
   * 领队「正在写」的段（#2592，useLeadStream 给出、按 started_at 排）：画成和正式领队消息同一套字段的气泡。
   * 单聊记录里已有换下它的正式消息（同一回合、以它的文字开头，chat.ts 的 streamReplaced）、或去掉空白后没有字的段不画。缺省为空。
   */
  streams?: readonly LeadStreamSegment[];
}

/** 一张要插进对话的卡 */
export interface TimelineCard {
  key: string;
  /** 题的时刻；null 表示不知道该插在哪，接在整条记录流后面 */
  at: string | null;
  node: ReactNode;
}

const word = (w: string): string => ` ${w}`;

/** 不在记录里、要按时刻插进记录流的条目（发件箱里还没送到的话、本机刚发的话）；`t` 为 null 表示时刻不明 */
interface Extra {
  t: number | null;
  render: () => RichItem;
}

/** 本机发话时刻与发件箱条目创建时刻之间允许差这么多（两边时钟不会完全一致） */
const SEND_SKEW_MS = 10_000;

const sameOwnerWords = (a: string, b: string): boolean => ownerWords(a).trim() === ownerWords(b).trim();

/**
 * 把时刻早于 `before` 的卡插进 `out`（#697、#1197）。卡的 `at` 早于第一条记录时它会排在整条记录流前面。
 * 卡是一行挂点的壳，不走 `sender` 那套靠左靠右的样子。
 */
function pushCardsBefore(
  out: RichItem[],
  cards: readonly TimelineCard[] | undefined,
  before: number | null,
  inserted: Set<string>,
): void {
  if (!cards) return;
  for (const card of cards) {
    if (inserted.has(card.key)) continue;
    const at = atMs(card.at);
    if (at === null) continue;
    if (before !== null && at >= before) continue;
    inserted.add(card.key);
    out.push({
      id: `card:${card.key}`,
      sender: 'system',
      text: '',
      slot: card.node,
    });
  }
}

export function lineId(line: ChatLine, index: number): string {
  return `${line.who}|${line.at || index}|${line.text.length}|${line.text.slice(0, 24)}`;
}

/**
 * 一条还留在发件箱里的话写成什么状态。状态词照 docs/design/rules.md 的「发送链的状态词」：
 * 不确定和未送达是两件事——不确定可能已经送到了，不能写成「未送达」，也不带「重试」（#1225）。
 * 消息部件只认四种状态，不确定借 failed 的三角记号，颜色在 timeline.css 里改成琥珀。
 */
function heldStatus(status: OutboxItem['status']): { status: MessageStatus; word: string; className?: string } | null {
  switch (status) {
    case 'held_for_idle':
    case 'withdraw_window':
    case 'pending_retry':
    case 'verifying':
      return { status: 'pending', word: '待送达' };
    case 'sending':
      return { status: 'sending', word: '发送中' };
    case 'uncertain':
      return { status: 'failed', word: '不确定', className: 'wbt-uncertain' };
    case 'undelivered':
      return { status: 'failed', word: '未送达' };
    default:
      return null;
  }
}

function localStatus(send: LocalSend, leadWorking: boolean): { status: MessageStatus; text: string } {
  if (send.status === 'sending') return { status: 'sending', text: word('发送中') };
  if (send.status === 'failed') return { status: 'failed', text: word(send.error ? `未送达：${send.error}` : '未送达') };
  // 领队工作中从终端外打进来的话要排到下一个工具间隙才被读，未进记录前写明等待原因（#2223）
  return { status: 'delivered', text: word(leadWorking ? '已送达 · 领队完成当前步骤后读取' : '已送达') };
}

/** 领队消息的标题：来源是事件（被叫醒后开口）出「主动汇报」。正式消息看 line.via，气泡看这段的 via（#2633），同一个出处 */
const viaTitle = (via: string | null): string | undefined => (via === 'event' ? '主动汇报' : undefined);

/**
 * 「正在写」的气泡（#2592）：标题、正文、底栏都和换下它的正式消息画出来的一样（标题按这段的 via，#2633）。
 * 底栏时刻取 updated_at（正式消息的 at 比最后一批早约 20 ms，同一分钟），没写完时接「 · 正在写」；
 * 正式消息会带「回复」时这里也带一个停用的，wbt-streaming 让它看不见但占位，换下前后行高不变。
 */
function streamItem(input: BuildInput, segment: LeadStreamSegment): RichItem {
  const id = `stream:${segment.id}`;
  const hhmm = formatTime(atMs(segment.updated_at));
  const actions: MessageAction[] = input.blocked ? [] : [{ label: '回复', action: 'quote', disabled: true }];
  return {
    id,
    sender: 'lead', // copy-ok: 消息发送者字段值
    text: segment.text,
    time: segment.final ? hhmm : `${hhmm} · 正在写`,
    title: viaTitle(segment.via),
    className: segment.final ? 'wbt-streaming' : 'wbt-streaming wbt-writing',
    actions,
    children: <ReplyView id={id} text={segment.text} live />,
  };
}

export function buildItems(input: BuildInput): RichItem[] {
  const out: RichItem[] = [];
  const { lines } = input;
  const leadAfter: boolean[] = Array.from({ length: lines.length }, () => false);
  // 已经插进对话的卡（`cards` 已按时刻排好，扫到比这一条早的就插进来）
  const inserted = new Set<string>();
  let seenLead = false;
  for (let i = lines.length - 1; i >= 0; i--) {
    leadAfter[i] = seenLead;
    if (lines[i]?.who !== 'you') seenLead = true;
  }

  let lastLead = -1;
  for (let i = lines.length - 1; i >= 0; i--) {
    if (lines[i]?.who !== 'you') {
      lastLead = i;
      break;
    }
  }

  // 题上没有时刻的卡（老数据没有 from_at）：不知道插在哪，按最旧的放——不能顶到最新一条后面去，
  // 那样会把它上面的消息挤出停在底部的视口（#1197）
  if (input.cards) {
    for (const card of input.cards) {
      if (atMs(card.at) !== null) continue;
      inserted.add(card.key);
      out.push({ id: `card:${card.key}`, sender: 'system', text: '', slot: card.node });
    }
  }

  // 发件箱里还没进记录的话、本机刚发还没对上记录的话：各按自己的时刻插进记录流（#1426）。
  // 记录照文件里的先后画；这些条目按时刻插在第一条比它晚的记录之前，时刻不明的排在最后。
  const shownHeld: { item: OutboxItem; status: { status: MessageStatus; word: string; className?: string } }[] = [];
  for (const item of input.held) {
    if (item.kind !== 'chat') continue;
    const st = heldStatus(item.status);
    if (!st) continue;
    if (item.status === 'held_for_idle' && !input.leadBusy) continue;
    shownHeld.push({ item, status: st });
  }
  // 发件箱里的话，记录里已经有了（字一样、不早于发话时刻）：只画记录那条，同一句话不画两次
  const lineUsed = new Set<number>();
  const inTranscript = new Set<string>();
  for (const { item } of shownHeld) {
    const sentAt = atMs(item.created_at ?? item.status_at);
    if (sentAt === null) continue;
    const j = lines.findIndex((line, k) => {
      const at = atMs(line.at);
      return !lineUsed.has(k) && line.who === 'you' && at !== null && at >= sentAt - SEND_SKEW_MS && sameWords(item.text, line.text);
    });
    if (j >= 0) {
      lineUsed.add(j);
      inTranscript.add(item.id);
    }
  }
  // 本机刚发的那句和发件箱里同一句是一条话：发件箱里有了（字一样、不早于发话时刻），只画发件箱那条，状态以它为准
  const held = shownHeld.filter(({ item }) => !inTranscript.has(item.id));
  const taken = new Set<string>();
  const merged = new Set<string>();
  for (const send of input.locals) {
    const hit = held.find(
      ({ item }) =>
        !taken.has(item.id) &&
        sameOwnerWords(item.text, send.text) &&
        (atMs(item.created_at ?? item.status_at) ?? 0) >= send.sentAt - SEND_SKEW_MS,
    );
    if (hit) {
      taken.add(hit.item.id);
      merged.add(send.id);
    }
  }

  const extras: Extra[] = [];
  // 「正在写」的段：写完的按 updated_at 当成一条记录插进去，没写完的放在最后
  const all = input.streams ?? [];
  const streams = all.filter((s) => s.text.trim() !== '' && !streamReplaced(s, lines, all));
  for (const segment of streams) {
    if (segment.final) extras.push({ t: atMs(segment.updated_at), render: () => streamItem(input, segment) });
  }
  for (const { item, status: st } of held) {
    // 只有确定没送到的才给「重试」：不确定的话可能已经到了，重发就是重说一遍（#1225）
    const stuck = item.status === 'undelivered';
    const heldError = input.heldErrors?.[item.id];
    extras.push({
      t: atMs(item.created_at ?? item.status_at),
      render: () => ({
        id: `held-${item.id}`,
        sender: 'user',
        text: item.text,
        time: formatTime(atMs(item.created_at ?? item.status_at)),
        status: st.status,
        statusText: heldError ? word(`未发出：${heldError}`) : word(st.word),
        className: st.className,
        actions: stuck ? [{ label: '重试', action: 'retry-held', disabled: input.offline, onClick: () => input.onRetryHeld(item.id) }] : [],
        children:
          input.heldEditable && item.status === 'held_for_idle' ? (
            <HeldRow item={item} offline={input.offline} body={<OwnerBody text={item.text} images={0} onJump={input.onJump} />} />
          ) : (
            <OwnerBody text={item.text} images={0} onJump={input.onJump} />
          ),
      }),
    });
  }
  const leadWorking = input.leadBusy && !input.blocked;
  for (const send of input.locals) {
    if (merged.has(send.id)) continue;
    const st = localStatus(send, leadWorking);
    extras.push({
      t: send.sentAt,
      render: () => ({
        id: send.id,
        sender: 'user',
        text: send.text,
        time: formatTime(send.sentAt),
        status: st.status,
        statusText: st.text,
        actions:
          send.status === 'failed'
            ? [
                { label: '重试', action: 'retry', disabled: input.offline, onClick: () => input.onRetry(send.id) },
                { label: '放回输入框', action: 'back', onClick: () => input.onTakeBack(send.id) },
              ]
            : [],
        children: <OwnerBody text={ownerWords(send.text)} images={0} onJump={input.onJump} />,
      }),
    });
  }
  // 时刻不明的排最后；其余按时刻，同一时刻保持先后
  const rank = (x: Extra): number => (x.t === null ? Number.POSITIVE_INFINITY : x.t);
  extras.sort((a, b) => (rank(a) === rank(b) ? 0 : rank(a) < rank(b) ? -1 : 1));
  let nextExtra = 0;
  const flushExtra = (x: Extra): void => {
    // 题卡按它自己的时刻插在这条之前（#697、#1197）
    pushCardsBefore(out, input.cards, x.t, inserted);
    out.push(x.render());
  };
  // 时刻早于这条记录的条目先画出来
  const flushBefore = (at: number | null): void => {
    if (at === null) return;
    for (let x = extras[nextExtra]; x && x.t !== null && x.t < at; x = extras[nextExtra]) {
      flushExtra(x);
      nextExtra += 1;
    }
  };

  for (let i = Math.max(0, input.from); i < lines.length; i++) {
    const line = lines[i];
    if (!line) continue;
    flushBefore(atMs(line.at));
    if (input.dividerIndex === i) {
      out.push({ id: DIVIDER_ID, sender: 'system', text: '', isNewDivider: true });
    }
    // 题卡按它自己的时刻插在这一条之前（#697、#1197）
    pushCardsBefore(out, input.cards, atMs(line.at), inserted);
    const id = lineId(line, i);
    const time = formatTime(atMs(line.at));
    if (isWatchNote(line)) {
      // 值守程序提醒（#1647）：不是 Owner 说的，收成居中一行，不走靠右气泡那套，也不算「最后一条自己的话」
      out.push({ id, sender: 'system', text: '', slot: <WatchNote text={line.text} time={time} /> });
    } else if (line.who === 'you') {
      out.push({
        id,
        sender: 'user',
        text: line.text,
        time,
        status: 'delivered',
        statusText: word(leadAfter[i] ? '领队已回复' : '已送达'),
        children: <OwnerBody text={line.text} images={line.images} onJump={input.onJump} />,
      });
    } else {
      const actions: MessageAction[] =
        input.blocked || !line.text.trim() ? [] : [{ label: '回复', action: 'quote', onClick: () => input.onReply(id, line.text) }];
      out.push({
        id,
        sender: 'lead', // copy-ok: 消息发送者字段值
        text: line.text,
        time,
        title: viaTitle(line.via),
        className: input.asking && i === lastLead ? 'wbt-asking' : undefined,
        actions,
        children: <LeadBody id={id} text={line.text} />,
      });
    }
  }

  // 时刻晚于最后一条记录的条目（含时刻不明的）接在记录流后面
  while (nextExtra < extras.length) {
    const x = extras[nextExtra];
    if (!x) break;
    flushExtra(x);
    nextExtra += 1;
  }
  // 没写完的段在所有话之后：早于它最近一次变化的卡先插好
  for (const segment of streams) {
    if (segment.final) continue;
    pushCardsBefore(out, input.cards, atMs(segment.updated_at), inserted);
    out.push(streamItem(input, segment));
  }
  // 时刻晚于最后一条记录的卡（含没有记录时唯一的卡）：接在记录流后面，它在最新一条之后
  pushCardsBefore(out, input.cards, null, inserted);

  // 只有最后一条「已送达」的话带颜色：它后面还有一条在「发送中」时，前面的都是灰的；待送达、未送达不管在哪条上都照常带颜色
  let lastDelivered = -1;
  let sendingAfter = false;
  out.forEach((it, i) => {
    if (it.sender !== 'user' || it.isNewDivider) return;
    if (it.status === 'delivered') {
      lastDelivered = i;
      sendingAfter = false;
    } else if (it.status === 'sending') {
      sendingAfter = true;
    }
  });
  out.forEach((it, i) => {
    if (it.sender === 'user' && it.status === 'delivered') it.isLastUserMessage = i === lastDelivered && !sendingAfter;
  });
  return out;
}
