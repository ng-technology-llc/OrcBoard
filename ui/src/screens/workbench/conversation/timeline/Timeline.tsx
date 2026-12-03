/**
 * 工作台的对话时间线：读领队单聊记录，按时间排，追加不跳；上翻时不抢滚动；刷新后滚动位置还在。
 * 本机刚发的话立刻显示，服务端记录里出现后撤下；发件箱里还没送到的话排在最后；
 * 领队在工作时，最末一行写它在做什么。领队正在写的那段话（推送来的）垫在最后，记录里出现正式消息时同一次重画换下（#2592）。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { ReactNode } from 'react';
import { outboxRetry } from '../../../../api/endpoints/outbox-retry';
import { errorText } from '../../../../cards/ask/ask-util';
import { usePeek } from '../../../../api/peek';
import { useLeadStream } from '../../../../api/stream';
import { readLeadSeen, writeLeadSeen } from '../../../../api/storage';
import type { Lead } from '../../../../api/types';
import { MessageList } from '../../../../parts/messages';
import { Text } from '../../../../parts/Text';
import { appendDraft } from '../../../../api/drafts';
import { focusComposeBox, setPaneQuote } from '../quote/store';
import { quotePlain } from '../quote/format';
import { atMs, earlierCount, latestAt, linesFromPeek, planDivider, resolveSends } from './chat';
import { buildItems, DIVIDER_ID, lineId } from './buildItems';
import type { TimelineCard } from './buildItems';
import { noteServerChat, removeLocalSends, useLocalSends, useSendTick } from './sendStore';
import { retrySend } from './retry';
import { useSeen } from './useSeen';
import { AnsweredNotes } from './AnsweredNotes';
import { WorkingLine } from './WorkingLine';
import './timeline.css';

export interface TimelineProps {
  lead: NonNullable<Lead>;
  /** 领队有几个问题等着你回答（数数处给的数）：大于 0 时最后一条领队消息带 wbt-asking 标记（不画线，#1648） */
  asking: number;
  offline: boolean;
  /**
   * 按题的时刻排进对话里的卡（#697、#1197）。工作台根在父层算好交进来，
   * 对话块和答题卡块不互相引用；不传就不插卡。
   */
  cards?: readonly TimelineCard[];
  /** 手机对话：待送达行带「改」「撤」（见 buildItems 的 heldEditable）；桌面不传 */
  heldEditable?: boolean;
}

const AWAY_MS = 5 * 60 * 1000;

function scrollerOf(root: HTMLElement | null): HTMLElement | null {
  return root ? root.querySelector<HTMLElement>('[data-testid="message-list"]') : null;
}

export function Timeline({ lead, asking, offline, cards, heldEditable = false }: TimelineProps) {
  const pane = lead.pane;
  const rootRef = useRef<HTMLDivElement | null>(null);
  const peek = usePeek(pane, '2s', { screen: 0 });
  const parsed = useMemo(() => linesFromPeek(peek.data), [peek.data]);
  const loaded = peek.data !== undefined || peek.isError;
  const locals = useLocalSends(pane);
  const sendTick = useSendTick(pane);
  const streams = useLeadStream(pane);

  // 上次看到的时刻：进来时取一次，这一次访问里一直用它画「以下为新消息」
  const [since, setSince] = useState<number | null>(() => atMs(readLeadSeen(pane)));
  const hiddenAt = useRef(0);
  const [foldOpen, setFoldOpen] = useState(false);
  const autoOpened = useRef(false);
  const [newBelow, setNewBelow] = useState(false);
  const atBottom = useRef(true);
  const prevCount = useRef(0);
  const [jump, setJump] = useState<{ id: string; at: number } | null>(null);
  const jumpDone = useRef(0);

  useEffect(() => {
    noteServerChat(pane, parsed.lines);
  }, [pane, parsed.lines]);

  // 本机发出的话在记录里找到自己就撤下
  const pending = useMemo(() => locals.map((l) => ({ id: l.id, text: l.text, baseline: l.baseline })), [locals]);
  const resolvedIds = useMemo(() => resolveSends(pending, parsed.lines), [pending, parsed.lines]);
  useEffect(() => {
    removeLocalSends(resolvedIds);
  }, [resolvedIds]);
  const liveLocals = useMemo(() => locals.filter((l) => !resolvedIds.includes(l.id)), [locals, resolvedIds]);

  // 发出后 1.5 秒读一次领队最新消息
  const refetch = peek.refetch;
  useEffect(() => {
    if (sendTick === 0) return undefined;
    const timer = setTimeout(() => void refetch(), 1500);
    return () => clearTimeout(timer);
  }, [sendTick, refetch]);

  // 页面在后台超过 5 分钟再回来，算新的一次访问
  useEffect(() => {
    const onChange = () => {
      if (document.visibilityState === 'hidden') {
        hiddenAt.current = Date.now();
        return;
      }
      const away = hiddenAt.current > 0 && Date.now() - hiddenAt.current > AWAY_MS;
      hiddenAt.current = 0;
      if (away) {
        setSince(atMs(readLeadSeen(pane)));
        autoOpened.current = false;
      }
    };
    document.addEventListener('visibilitychange', onChange);
    return () => document.removeEventListener('visibilitychange', onChange);
  }, [pane]);

  // 屏幕上的消息算看过：把最新一条的时刻记下
  useEffect(() => {
    if (document.visibilityState !== 'visible') return;
    const latest = latestAt(parsed.lines);
    if (latest === null) return;
    const stored = atMs(readLeadSeen(pane));
    if (stored === null || latest > stored) writeLeadSeen(pane, new Date(latest).toISOString());
  }, [pane, parsed.lines]);

  const earlier = earlierCount(parsed.lines.length, parsed.fromTurns);
  const divider = useMemo(() => planDivider(parsed.lines, since), [parsed.lines, since]);
  useEffect(() => {
    if (divider.index !== null && divider.index < earlier && !autoOpened.current) {
      autoOpened.current = true;
      setFoldOpen(true);
    }
  }, [divider.index, earlier]);

  const replyShown = parsed.lines.some((l) => l.who !== 'you' && l.text.trim() !== '');
  useSeen({
    pane,
    status: lead.status,
    signature: `${lead.label}|${lead.needs_you ? 1 : 0}`,
    replyShown,
  });

  const onReply = useCallback(
    (id: string, text: string) => {
      setPaneQuote(pane, quotePlain(text), id);
      focusComposeBox();
    },
    [pane],
  );
  const onJump = useCallback(
    (quote: string, trigger: HTMLElement) => {
      void trigger;
      const needle = quote.replace(/\s+/g, '');
      let hit = -1;
      for (let i = parsed.lines.length - 1; i >= 0; i--) {
        const line = parsed.lines[i];
        if (!line || line.who === 'you') continue;
        const plain = quotePlain(line.text).replace(/\s+/g, '');
        if (plain.includes(needle.replace(/…$/, '')) || needle.startsWith(plain.slice(0, 40))) {
          hit = i;
          break;
        }
      }
      if (hit < 0) return;
      if (hit < earlier) setFoldOpen(true);
      const target = parsed.lines[hit];
      if (target) setJump({ id: lineId(target, hit), at: Date.now() });
    },
    [parsed.lines, earlier],
  );
  const onRetry = useCallback(
    (id: string) => {
      const send = locals.find((l) => l.id === id);
      if (send) void retrySend(send);
    },
    [locals],
  );
  // 发件箱那一条「重试」失败：就地写没发出去和原因（写法照答题卡里的发件箱卡 HeldCard，#2471）；再点重试先清掉
  const [heldErrors, setHeldErrors] = useState<Readonly<Record<string, string>>>({});
  const onRetryHeld = useCallback((id: string) => {
    setHeldErrors((prev) => {
      if (!(id in prev)) return prev;
      const next = { ...prev };
      delete next[id];
      return next;
    });
    void outboxRetry({ id }).catch((err: unknown) => {
      setHeldErrors((prev) => ({ ...prev, [id]: errorText(err) }));
    });
  }, []);
  const onTakeBack = useCallback(
    (id: string) => {
      const send = locals.find((l) => l.id === id);
      if (!send) return;
      removeLocalSends([id]);
      appendDraft(pane, send.text);
      focusComposeBox();
    },
    [locals, pane],
  );

  const from = foldOpen ? 0 : earlier;
  const items = useMemo(
    () =>
      buildItems({
        lines: parsed.lines,
        from,
        dividerIndex: divider.index,
        locals: liveLocals,
        held: lead.held?.items ?? [],
        leadBusy: lead.status === 'working' || lead.status === 'blocked',
        offline,
        asking: asking > 0,
        blocked: lead.status === 'blocked',
        onReply,
        onJump,
        onRetry,
        onRetryHeld,
        heldErrors,
        onTakeBack,
        cards,
        heldEditable,
        streams,
      }),
    [parsed.lines, from, divider.index, liveLocals, lead.held, lead.status, asking, offline, onReply, onJump, onRetry, onRetryHeld, heldErrors, onTakeBack, cards, heldEditable, streams],
  );

  // 点已发消息里的引用后：滚到原消息、闪一下、把焦点交给它的「回复」
  useLayoutEffect(() => {
    if (!jump || jumpDone.current === jump.at) return;
    const root = rootRef.current;
    const row = root ? root.querySelector<HTMLElement>(`[data-message-id="${CSS.escape(jump.id)}"]`) : null;
    if (!row) return;
    jumpDone.current = jump.at;
    row.scrollIntoView({ block: 'center' });
    row.classList.remove('wbt-flash');
    void row.offsetWidth;
    row.classList.add('wbt-flash');
    row.querySelector<HTMLElement>('.message-action-btn')?.focus({ preventScroll: true });
  }, [jump, items]);

  // 顶边渐隐：消息区已经往下滚、上面还有内容时挂上 data-scrolled（样式在 timeline.css）。
  // 滚动事件管往后的变化；内容刷新、列表晚挂出来时这里补一次当前位置。
  useLayoutEffect(() => {
    const root = rootRef.current;
    const el = scrollerOf(root);
    root?.toggleAttribute('data-scrolled', (el?.scrollTop ?? 0) > 0);
  }, [items]);

  // 自己发话：不管停在哪，跳回最底
  useLayoutEffect(() => {
    if (sendTick === 0) return;
    const el = scrollerOf(rootRef.current);
    if (el) el.scrollTop = el.scrollHeight;
    atBottom.current = true;
    setNewBelow(false);
  }, [sendTick, liveLocals.length]);

  // 上翻时来了新消息：底边提示「有新消息 ↓」。监听挂在根上（捕获阶段收列表的滚动），
  // 列表容器可能晚于「已读取」才挂出（正文的库还没到时先不挂，#1244），不能只挂在挂载时的那个元素上。
  useEffect(() => {
    const root = rootRef.current;
    if (!root) return undefined;
    const onScroll = (e: Event) => {
      const el = scrollerOf(root);
      if (!el || e.target !== el) return;
      atBottom.current = el.scrollHeight - el.scrollTop - el.clientHeight <= 40;
      if (atBottom.current) setNewBelow(false);
      root.toggleAttribute('data-scrolled', el.scrollTop > 0);
    };
    root.addEventListener('scroll', onScroll, { passive: true, capture: true });
    return () => root.removeEventListener('scroll', onScroll, { capture: true });
  }, [pane]);
  const count = items.filter((it) => it.id !== DIVIDER_ID).length;
  useEffect(() => {
    if (count > prevCount.current && prevCount.current > 0 && !atBottom.current) setNewBelow(true);
    prevCount.current = count;
  }, [count]);

  const backToEnd = () => {
    const el = scrollerOf(rootRef.current);
    if (el) el.scrollTop = el.scrollHeight;
    atBottom.current = true;
    setNewBelow(false);
  };

  const foldRow: ReactNode =
    earlier > 0 ? (
      <button
        type="button"
        className="wbt-fold"
        aria-expanded={foldOpen}
        onClick={() => setFoldOpen((v) => !v)}
      >
        {`更早的 ${earlier} 条 ${foldOpen ? '▾' : '▸'}`}
      </button>
    ) : null;
  const fold: ReactNode = (
    <>
      {foldRow}
      <AnsweredNotes notes={lead.answered_notes ?? []} />
    </>
  );

  const footer: ReactNode = <WorkingLine lead={lead} />;

  return (
    <div className="wbt-root" data-testid="wb-conversation" ref={rootRef}>
      <h2 className="wbt-title">聊天</h2>
      {loaded ? (
        <div className="wbt-body">
          <MessageList
            key={pane}
            messages={items}
            storageKey={`orcboard.wb-scroll.${pane}`}
            emptyText="暂无对话：领队的会话记录中没有可显示的消息"
            header={fold}
            footer={footer}
          />
          {newBelow ? (
            <button type="button" className="wbt-new-below" onClick={backToEnd}>
              有新消息 ↓
            </button>
          ) : null}
        </div>
      ) : (
        <p className="wbt-loading">
          <Text>正在读取对话…</Text>
        </p>
      )}
    </div>
  );
}
