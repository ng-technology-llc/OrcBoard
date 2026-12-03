import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { FormEvent } from 'react';
import type { Lead } from '../../../api/types';
import { AskCard } from '../../../cards/ask/AskCard';
import { ReminderBar } from '../cards/ReminderBar';
import { parseRawAsks, readProp, readString } from '../cards/parseData';
import { Text } from '../../../parts/Text';
import type { WaitingCard } from '../cards/types';
import { Timeline } from '../conversation/timeline/Timeline';
import type { TimelineCard } from '../conversation/timeline/buildItems';
import styles from './phone.module.css';

export type AskItem = NonNullable<NonNullable<Lead>['report']>['asks'][number];
export type AskOption = NonNullable<AskItem['options']>[number];

interface PhoneConversationViewProps {
  lead: NonNullable<Lead>;
  /** 领队有几个问题等着你回答（countsOf 给的数），交给时间线 */
  asking: number;
  isDisconnected: boolean;
  isTouch: boolean;
  /** 软键盘弹起/收起：对话区高度会变，最新一条要留在眼前（#699 的 G5） */
  isKeyboardUp?: boolean;
  projectName: string;
  /** 底部块里「待你回答」那一行是否点开着（卡在底部块里，#2352） */
  expanded: boolean;
  /** 已结算的卡（已回答待确认、不回答、发送中）：放进时间线按时刻显示，不进提醒条 */
  settled: WaitingCard[];
}

/**
 * 底部块里那一张卡的样子：题目题号、领队建议、选项、自行填写、次要动作都由共用卡给。
 * 卡按题目编号（card.key）挂 key：提醒条始终在同一个位置画「当前这一张」，答完一题换到下一题时
 * 不挂 key 的话 React 会复用上一张的组件，连同它记着的「已发出」一起画到下一题上（#1767）。
 * 断线时卡上的选项、自行填写、跳过停用，和宽屏、手机首页一致。
 */
function cardOf(card: WaitingCard, pane: string, projectName: string, offline: boolean) {
  if (card.kind === 'dialog' && card.dialog) {
    return <AskCard key={card.key} dialog={card.dialog} pane={pane} projectName={projectName} order={card.order} offline={offline} nudgeWithAge />;
  }
  if (card.kind === 'ask' && card.ask) {
    return <AskCard key={card.key} ask={card.ask} pane={pane} projectName={projectName} order={card.order} offline={offline} nudgeWithAge />;
  }
  return null;
}

export function PhoneConversationView({
  lead,
  asking,
  isDisconnected,
  isTouch,
  isKeyboardUp = false,
  projectName,
  expanded,
  settled,
}: PhoneConversationViewProps) {
  const pane = lead.pane;
  const conversationRef = useRef<HTMLElement | null>(null);

  // 键盘弹起、收起时对话区的高度会变，消息列表自己不会跟着重滚（它只在消息变化时跟底）：
  // 高度一变就把最新一条重新留在眼前。只在原本停在底部时跟，往上翻着看的不抢。
  // 量到的是排版前的高度，所以用 ResizeObserver 在高度真的变了之后再补一次；
  // 「原本停在底部」按变化前那一瞬间算，滚完以后重新记。
  // 消息列表是读到消息以后才渲染出来的（挂载时还没有），所以不在挂载时一次找定：
  // 观察对话区本身，DOM 一变就确认列表有没有被观察到（对同一个节点重复 observe 无影响）；
  // 输入框长高、键盘弹起都会让对话区变矮，列表跟着缩，这时要把最新一条留在眼前（#1352）。
  useLayoutEffect(() => {
    const root = conversationRef.current;
    if (!root) return undefined;
    const listOf = () => root.querySelector<HTMLElement>('[data-testid="message-list"]');
    let pinned = true;
    const toBottom = () => {
      const list = listOf();
      const active = document.activeElement;
      if (list && active instanceof HTMLElement && list.contains(active) && active.closest('.ask-card')) return;
      if (list && pinned) list.scrollTop = list.scrollHeight;
    };
    // scroll 不冒泡：在捕获阶段接，只认消息列表自己的滚动
    const onScroll = (event: Event) => {
      const list = listOf();
      if (!list || event.target !== list) return;
      pinned = list.scrollHeight - list.scrollTop - list.clientHeight <= 40;
    };
    const observer = new ResizeObserver(toBottom);
    const observeList = () => {
      const list = listOf();
      if (list) observer.observe(list);
    };
    observer.observe(root);
    observeList();
    const mutations = new MutationObserver(observeList);
    mutations.observe(root, { childList: true, subtree: true });
    root.addEventListener('scroll', onScroll, { passive: true, capture: true });
    return () => {
      root.removeEventListener('scroll', onScroll, { capture: true });
      mutations.disconnect();
      observer.disconnect();
    };
  }, []);

  // 键盘状态一变就补一次：这时 ResizeObserver 未必回调（高度可能还没改），先跟一次排队尾；
  // 焦点在对话流里重新回答的卡上时留住当前输入框，不把人拖走
  useLayoutEffect(() => {
    const list = conversationRef.current?.querySelector<HTMLElement>('[data-testid="message-list"]');
    if (!list) return;
    const active = document.activeElement;
    if (active instanceof HTMLElement && list.contains(active) && active.closest('.ask-card')) {
      active.scrollIntoView({ block: 'nearest' });
      return;
    }
    list.scrollTop = list.scrollHeight;
  }, [isKeyboardUp]);

  // 键盘钩子（kb-up / kb-card）：焦点落进底部块里答题卡的自行填写框（可打字框部件，class 是 compose-textarea）
  // 时收起底部导航；底部块整块（连同展开的卡和输入行）贴在键盘上沿（#2352，样式在 phone.module.css 的键盘一段）。
  // 对话流里的卡重新回答时不加 kb-card，随普通页面输入滚动（#2279）。
  // 加的条件看输入框、撤的条件看整张卡：点卡里的选项/「发送」时焦点在卡内移动，不能拆掉这段排版，
  // 否则按钮在 mousedown 和 mouseup 之间被重排走，click 落不到它身上。
  const REMINDER = '.lp-reminder';
  const CARD_FIELD = `${REMINDER} .ask-card .compose-textarea`;
  useEffect(() => {
    const inReminder = (target: EventTarget | null): boolean =>
      target instanceof Element && target.closest(REMINDER) !== null;

    // 加：焦点落进提醒条里答题卡的自行填写框（可打字框部件，class 是 compose-textarea）。
    const onFocusIn = (e: FocusEvent) => {
      const target = e.target;
      if (!(target instanceof Element)) return;
      if (!target.closest(CARD_FIELD)) return;
      document.documentElement.classList.add('kb-up', 'kb-card');
    };
    // 撤：在提醒条以外按下。卡里的按钮（选项、发送）、提醒条本身都不撤——
    // 撤了就等于在 pointerdown 和 pointerup 之间把按钮重排走，WebKit 上 click 会落空
    // （实测：mousedown 后焦点先交给提醒条的容器，那时撤掉这段排版，mouseup 已经不在按钮上了）。
    // 不看 focusout 决定撤不撤：各引擎在按下的瞬间把焦点交给谁并不一样。
    const onPointerDown = (e: Event) => {
      if (inReminder(e.target)) return;
      document.documentElement.classList.remove('kb-up', 'kb-card');
    };
    document.addEventListener('focusin', onFocusIn);
    document.addEventListener('pointerdown', onPointerDown, true);
    return () => {
      document.removeEventListener('focusin', onFocusIn);
      document.removeEventListener('pointerdown', onPointerDown, true);
      document.documentElement.classList.remove('kb-up', 'kb-card');
    };
  }, []);

  // 提醒条收起（或这道题没了）：卡片不再展开，这段排版跟着撤
  useEffect(() => {
    if (expanded) return;
    document.documentElement.classList.remove('kb-up', 'kb-card');
  }, [expanded]);

  const timelineCards = useMemo<TimelineCard[]>(() => {
    const out: TimelineCard[] = [];
    for (const card of settled) {
      const node = cardOf(card, pane, projectName, isDisconnected);
      if (node) out.push({ key: card.key, at: card.at ?? null, node });
    }
    return out;
  }, [settled, pane, projectName, isDisconnected]);


  return (
    <main
      ref={conversationRef}
      className={`lp-conv lead-left ${styles.conversation}`}
    >
      {/* 消息区：和 1440 同一份时间线（读 /api/peek、主动汇报、更早的 N 条、发件箱、已结算的卡都在里面） */}
      <div className={styles.chatList}>
        <Timeline key={pane} lead={lead} asking={asking} offline={isDisconnected} cards={timelineCards} heldEditable />
      </div>

      {/* 触屏上不显示 Shift+Enter 一类提示：这个标记给样式用，判断和发话框一致 */}
      {isTouch ? <span className={styles.touchMark} data-touch="yes" aria-hidden="true" /> : null}
    </main>
  );
}

interface PhoneDockRowProps {
  lead: NonNullable<Lead>;
  isDisconnected: boolean;
  isKeyboardUp: boolean;
  projectName: string;
  /** 待答的卡：收在底部块第一行「待你回答」里，点开才在块里展开（#2352） */
  cards: WaitingCard[];
  currentIndex: number;
  expanded: boolean;
  onToggle: () => void;
  onStep: (delta: number) => void;
}

/**
 * 底部块的第一行（#2352，规矩 docs/design/rules.md「聊天页输入框（连同提醒那一行）」）：画在发送框那一块里、输入行上方。
 * 有待答题时是「● 待你回答 N · 题目 ▸」（共用的提醒条，点开时卡在这一块里展开）；
 * 没有待答题、领队在报告里写了 waiting_on_owner 时是「领队等你定 · 那句话 ▸」，点开在原地展开全文。两种不会同时出现。
 * 都没有时不画，底部块就是原来的胶囊。
 */
export function PhoneDockRow({
  lead,
  isDisconnected,
  isKeyboardUp,
  projectName,
  cards,
  currentIndex,
  expanded,
  onToggle,
  onStep,
}: PhoneDockRowProps) {
  const pane = lead.pane;
  // 「领队等你定」点开的是哪个领队的：换领队（PhoneWorkbench 不按领队重挂）后回到收起
  const [openPane, setOpenPane] = useState<string | null>(null);
  const waitingOpen = openPane === pane;
  const rowRef = useRef<HTMLDivElement | null>(null);

  // 键盘弹起、收起时底部块里展开的部分变矮变高：焦点在卡里的自行填写框时，把它留在块内滚动区的可见处
  useLayoutEffect(() => {
    const active = document.activeElement;
    if (active instanceof HTMLElement && rowRef.current?.contains(active)) active.scrollIntoView({ block: 'nearest' });
  }, [isKeyboardUp]);

  // 卡里的自行填写框打字长高时，把它留在块内滚动区的可见处（不然框和卡里的「发送」会被展开区裁掉）
  const keepTypingInView = (e: FormEvent<HTMLDivElement>) => {
    if (e.target instanceof HTMLTextAreaElement) e.target.scrollIntoView({ block: 'nearest' });
  };

  // 领队等你定的事没有结构化的题时，写在报告的 waiting_on_owner 里：和宽屏 WorkbenchCards 同一口径，有题时由题列着（#1880）
  const ownerWaiting = readString(readProp(lead, 'report'), 'waiting_on_owner')?.trim() ?? '';
  const showOwnerWaiting = ownerWaiting !== '' && parseRawAsks(lead).length === 0;
  const currentCard = cards[currentIndex] ?? cards[0];

  if (currentCard) {
    return (
      <div ref={rowRef} className={styles.dockRow} onInput={keepTypingInView}>
        <ReminderBar
          pane={pane}
          card={currentCard}
          currentIndex={currentIndex}
          total={cards.length}
          expanded={expanded}
          onToggle={onToggle}
          onStep={onStep}
        >
          {cardOf(currentCard, pane, projectName, isDisconnected)}
        </ReminderBar>
      </div>
    );
  }
  if (!showOwnerWaiting) return null;
  return (
    <div ref={rowRef} className={styles.dockRow}>
      <button
        type="button"
        className={`wb-owner-waiting ${styles.waitingRow}`}
        data-owner-waiting=""
        aria-expanded={waitingOpen}
        onClick={() => setOpenPane(waitingOpen ? null : pane)}
      >
        <span className={`wb-owner-waiting__label ${styles.waitingLabel}`}>领队等你定</span>
        <Text className={styles.waitingText}>{ownerWaiting}</Text>
      </button>
    </div>
  );
}

export default PhoneConversationView;
