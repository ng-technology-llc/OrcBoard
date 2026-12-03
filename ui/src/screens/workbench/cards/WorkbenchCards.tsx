/**
 * 工作台「答题卡嵌入与待你回答提醒条」块（#1197，照 docs/design/lead-desk.md 的
 * 「对话按时间排与输入框上方固定提醒条」那一节）。
 * 这个块只管自己在对话栏里的挂点：输入框上方的固定提醒条、点它向上就地展开的卡、浮动跳转按钮。
 * 卡按题的时刻插进对话（:115）由对话块负责；两块互不引用，共用 `../card-state.tsx` 的数据与画法，
 * 「哪张卡在提醒条处展开」经工作台根的 context 说（:118）。
 * 不变式：除 as const 外没有类型断言；画面不引用别的画面。
 */

import React, { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { buildCards, renderCard, useCardState, useOpenCards } from '../card-state';
import { parseRawAsks, readProp, readString } from './parseData';
import { Text } from '../../../parts/Text';
import { useWorkbenchCards } from '../card-focus';
import { ReminderBar } from './ReminderBar';
import { JumpButton } from './JumpButton';
import type { WaitingCard, WorkbenchCardsProps } from './types';
import './cards.css';

interface CurrentCard {
  ws: string;
  /** 当前题的 `WaitingCard.key`；一道题都没有过时是 null */
  key: string | null;
  /** 它上一次所在的位置：这道题没了以后，换成这个位置上的题 */
  index: number;
}

/** 在现在的题里找出当前题：先按题目找，找不到再按原来的位置找。一道题都没有时原样留着 */
function resolveCurrent(current: CurrentCard, ws: string, cards: readonly WaitingCard[]): CurrentCard {
  const base = current.ws === ws ? current : { ws, key: null, index: 0 };
  const found = base.key === null ? -1 : cards.findIndex((c) => c.key === base.key);
  const index = found >= 0 ? found : base.index < cards.length ? base.index : 0;
  const card = cards[index];
  return card ? { ws, key: card.key, index } : base;
}

export function WorkbenchCards({ ws, project, offline = false }: WorkbenchCardsProps): React.JSX.Element | null {
  // 数据从工作台根的父层来（两块共用一份，插进时间线的那份也在那边算）；单独用时按 props 自己算一份
  const ctx = useWorkbenchCards();
  const ownData = useMemo(() => (ctx.data.pane ? null : buildCards(project)), [ctx.data.pane, project]);
  const ownState = useCardState();
  const [ownExpanded, setOwnExpanded] = useState<string | null>(null);

  const data = ownData ?? ctx.data;
  const actions = ownData ? { handledActions: ownState.handledActions, onHandled: ownState.onHandled, onUndo: ownState.onUndo } : ctx.actions;
  const expandedKey = ownData ? ownExpanded : ctx.expandedKey;
  const setExpandedKey = ownData ? setOwnExpanded : ctx.setExpandedKey;
  const hasNudgeMessage = ownData ? ownState.hasNudgeMessage : ctx.hasNudgeMessage;
  // 断线态由工作台根在父层读好，经 context 给；单独用（没有工作台根）时才用 props
  const offlineNow = ownData ? offline : ctx.offline;

  const openCards = useOpenCards(data, actions.handledActions);

  // 领队等你定的事没有结构化的题时，写在报告的 waiting_on_owner 里（#1171）
  const lead = readProp(project, 'lead'); // copy-ok: 数据来源字段值
  const ownerWaiting = readString(readProp(lead, 'report'), 'waiting_on_owner')?.trim() ?? '';
  const showOwnerWaiting = ownerWaiting !== '' && parseRawAsks(lead).length === 0;

  // 当前题按题目认，不按下标认（#2727）：前面的题答掉、插进新题或重排，都还是这道题；
  // 它自己没了（答掉、撤回）才换成原位置上的题，原位置也没有了就回到第一题。
  // 题目的 key 在不同项目里会重名（都叫 file:Q1），换项目就从第一题重新认
  const [current, setCurrent] = useState<CurrentCard>({ ws, key: null, index: 0 });
  const totalCards = openCards.length;
  const resolved = resolveCurrent(current, ws, openCards);
  // 位置或题目变了就在这次渲染里记下，下一次刷新从新的位置认起
  if (resolved.ws !== current.ws || resolved.key !== current.key || resolved.index !== current.index) setCurrent(resolved);
  const currentIndex = resolved.index;
  const currentCard = openCards[currentIndex];
  // 展开状态跟着「哪张卡在展开」走：切到另一张卡，原来那张自动收起
  const expanded = Boolean(currentCard && expandedKey === currentCard.key);

  const isBlocked = data.blocked;

  useEffect(() => {
    const composeEls = document.querySelectorAll<HTMLElement>('#lead-compose, #wb-compose, .wb-compose');
    if (composeEls.length === 0) return;
    for (const composeEl of composeEls) {
      if (isBlocked) {
        composeEl.style.display = 'none';
        composeEl.setAttribute('aria-hidden', 'true');
      } else {
        composeEl.style.removeProperty('display');
        composeEl.removeAttribute('aria-hidden');
      }
    }
    return () => {
      for (const composeEl of composeEls) {
        composeEl.style.removeProperty('display');
        composeEl.removeAttribute('aria-hidden');
      }
    };
  }, [isBlocked]);

  const handleToggleReminder = useCallback(() => {
    setExpandedKey(expanded ? null : (currentCard?.key ?? null));
  }, [expanded, currentCard, setExpandedKey]);

  const handleStep = useCallback(
    (delta: number) => {
      const index = Math.min(Math.max(currentIndex + delta, 0), totalCards - 1);
      const next = openCards[index];
      if (next) setCurrent({ ws, key: next.key, index });
    },
    [ws, currentIndex, totalCards, openCards],
  );

  // 卡收起来了（答完、或这一栏里没有卡了）就把展开状态收回去，别留一张空面板
  useEffect(() => {
    if (totalCards === 0 && expandedKey) setExpandedKey(null);
  }, [totalCards, expandedKey, setExpandedKey]);

  // 窄屏块式工作台展开卡时（cards.css「窄屏展开卡」那一档），答题卡块在块里滚、提醒条在块底 sticky 贴底。
  // 卡比块高时块停在顶上，提醒条就压在卡的最后一段上，正好是「发送」「跳过（领队定）」那几行（#1329）：
  // 390×844 非触屏多出卡里「打开终端」一行和发送框下「回车发送」一行，内容 609 高、块只有 540，
  // 提醒条 565–611 压住「不回答」525–569 的下沿；触屏正好放得下（567 对 567）。
  // 展开时把块滚到底：提醒条回到内容流的末尾，卡底的按钮全露出来，题目往上滚就能看（与 JumpButton 卡太高时对齐卡底同一个做法）。
  // 卡的内容是展开以后才插进来的，排版落定前块高、内容高还会变：变一次对一次，用户一动手（滚、点、按键）就不再自动对
  const rootRef = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    if (!expanded) return undefined;
    const scroller = rootRef.current?.closest<HTMLElement>(".wbk-block[data-block='cards']");
    if (!scroller) return undefined;
    const align = (): void => {
      const oy = getComputedStyle(scroller).overflowY;
      if (oy !== 'auto' && oy !== 'scroll') return;
      scroller.scrollTop = scroller.scrollHeight - scroller.clientHeight;
    };
    align();
    const observer = new ResizeObserver(align);
    observer.observe(scroller);
    if (rootRef.current) observer.observe(rootRef.current);
    const events = ['wheel', 'touchstart', 'keydown', 'pointerdown'] as const;
    let timer = 0;
    const stop = (): void => {
      observer.disconnect();
      window.clearTimeout(timer);
      for (const name of events) window.removeEventListener(name, stop);
    };
    // 2 秒：照 PhoneConversationView 首屏对齐的上限，过了就不再自动对，免得跟用户抢滚动
    timer = window.setTimeout(stop, 2000);
    for (const name of events) window.addEventListener(name, stop, { passive: true, once: true });
    return stop;
  }, [expanded, currentCard?.key]);


  const card = useMemo(
    () => (currentCard ? renderCard(currentCard, data, actions, offlineNow) : null),
    [currentCard, data, actions, offlineNow],
  );

  return (
    <div
      ref={rootRef}
      className="wb-cards"
      data-testid="wb-cards"
      data-blocked={isBlocked ? 'yes' : 'no'}
      data-cards-total={openCards.length}
      data-expanded={expanded ? 'yes' : 'no'}
      data-ws={ws}
    >
      {showOwnerWaiting ? (
        <div className="wb-owner-waiting" data-owner-waiting="">
          <span className="wb-owner-waiting__label">领队等你定</span>
          <Text>{ownerWaiting}</Text>
        </div>
      ) : null}

      {/* 催领队确认消息回显 */}
      {hasNudgeMessage ? (
        <div
          className="lead-you-receipt lp-nudge-message"
          data-testid="nudge-receipt"
          role="status"
        >
          已催领队确认 · 待送达
        </div>
      ) : null}

      {/* 浮动跳转按钮 */}
      <JumpButton askingCount={data.askingCount} />

      {/* 输入框上方的固定提醒条：点它就地展开卡片来答（在提醒条位置向上展开） */}
      {currentCard ? (
        <ReminderBar
          pane={data.pane}
          card={currentCard}
          currentIndex={currentIndex}
          total={totalCards}
          expanded={expanded}
          onToggle={handleToggleReminder}
          onStep={handleStep}
        >
          {expanded ? card : null}
        </ReminderBar>
      ) : null}
    </div>
  );
}

export default WorkbenchCards;
