/**
 * 首页待办区（Area A）：焦点卡片、其后项
 * （已回答、待领队确认的题收进卡下那组行里的「○ 待领队确认 N 项 ▸」，见 HomeRight，#1650）
 *
 * 规范：docs/design/home.md 第 1 节（有待办）
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import React, { useState, useCallback, useEffect, useRef } from 'react';
import type { ReactElement } from 'react';
import { AskCard } from '../../cards/ask/AskCard';
import type { HomeQuestionItem, HomeActionItem } from './home-types';
import { waitedSinceText } from '../../parts/words/duration';
import { Text } from '../../parts/Text';
import { useWidth } from '../../ui/useWidth';
import { projectActionEntries } from '../../model/counts';
import { countTodoItems, isActionEntryHandled } from '../../model/asks';
import { useHandledStore, type HandledRecord } from '../../parts/handled/handled';

/** 宽屏卡下露几行其余项；更多的进「全部 N 项 ›」 */
const REST_SHOWN = 3;

/**
 * 这一项在待你决定页点过「已处理」（同一份本机记录，parts/handled，#2089）：首页的数也不再算它。
 * 判定复用 model/asks.ts 的 isActionEntryHandled（与底部导航、待你决定页同口径）。
 */
function handledInInbox(item: HomeActionItem, handled: ReadonlyMap<string, HandledRecord>): boolean {
  const key = item.inboxKey;
  if (!key || !handled.has(key)) return false;
  const entry = projectActionEntries(item.project).find((e) => e.inboxKey === key);
  return entry ? isActionEntryHandled(entry, handled) : false;
}

export interface HomeTodoProps {
  questions: HomeQuestionItem[];
  actions: HomeActionItem[];
  onMarkActionHandled: (key: string, pane: string, title: string) => Promise<boolean>;
  offline?: boolean;
}

export function HomeTodo({
  questions,
  actions: allActions,
  onMarkActionHandled,
  offline = false,
}: HomeTodoProps): React.JSX.Element {
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);
  const [isSubmitting, setIsSubmitting] = useState(false);
  // 窄屏（<1024）的「查看对话」直接进手机整页 #leads/<项目>，同 HomeProgress（#1622）
  const { isNarrow } = useWidth();
  // 待你决定页点过「已处理」的不算待操作，「另有 N 项」「第 i 项，共 M 项」和那边同一个数（#2089）
  const { handled } = useHandledStore();
  const actions = allActions.filter((a) => !handledInInbox(a, handled));

  // 已回答或不回答的题（卡不再是展开的待答卡）留在最前面，焦点立刻落到下一道题
  const [sentKeys, setSentKeys] = useState<Set<string>>(() => new Set());
  const setSent = useCallback((key: string, sent: boolean) => {
    setSentKeys((prev) => {
      if (prev.has(key) === sent) return prev;
      const next = new Set(prev);
      if (sent) next.add(key);
      else next.delete(key);
      return next;
    });
  }, []);
  const sentQuestions = questions.filter((q) => sentKeys.has(q.key));
  const openQuestions = questions.filter((q) => !sentKeys.has(q.key));

  // 确定当前的焦点项
  const focusQ = openQuestions.find((q) => q.key === selectedKey) || openQuestions[0] || null;
  const focusAction = !focusQ ? actions.find((a) => a.key === selectedKey) || actions[0] || null : null;

  // 其余项：排除当前焦点项
  const restQuestions = openQuestions.filter((q) => q !== focusQ);
  const restActions = focusQ ? actions : actions.filter((a) => a !== focusAction);
  const restItems = [...restQuestions, ...restActions];

  const totalQ = openQuestions.length;
  const totalAct = actions.length;
  const totalAll = countTodoItems(totalQ, totalAct);
  // 手机卡下那一行：剩下的全是题写「其余 N 个问题」，夹着待办写「其余 N 项」（copy.md）
  const restLabel = restActions.length === 0
    ? `其余 ${restItems.length} 个问题`
    : `其余 ${restItems.length} 项`;

  // 焦点卡内「其余 N 项」：窄屏并进第一张卡作为最后一行，不再单独一块（#2348）
  const narrowRest: ReactElement | null =
    isNarrow && restItems.length > 0 ? (
      <section className="home-rest home-rest--in-card" aria-label="其余项">
        <a className="group-row home-rest-one" href="#inbox" data-inbox="1">
          <span className="group-row__main">{restLabel}</span>
          <span className="group-row__end" aria-hidden="true">›</span>
        </a>
      </section>
    ) : null;

  const questionCard = (item: HomeQuestionItem, className: string, foot?: ReactElement | null): ReactElement => (
    <div key={item.key} className={className}>
      <AskCard
        ask={item.ask}
        dialog={item.dialog}
        pane={item.pane}
        projectName={item.projectName}
        projectId={item.projectId}
        showTerminal
        offline={offline}
        onSentChange={(sent: boolean) => setSent(item.key, sent)}
      />
      {foot ?? null}
    </div>
  );
  // 卡底计数「i / N」（copy.md）：只有一道题时不写（polish-2026-11-21 第 31 条）；另有待操作时照旧补一句
  const focusFoot: ReactElement | null =
    focusQ && (totalQ > 1 || totalAct > 0) ? (
      <div className="home-count">
        {totalQ > 1 ? (
          <p className="home-count__main">
            {openQuestions.indexOf(focusQ) + 1} / {totalQ}
          </p>
        ) : null}
        {totalAct > 0 ? <p className="home-count__extra">另有 {totalAct} 项待操作</p> : null}
      </div>
    ) : null;
  const focusCardTail: ReactElement | null =
    focusFoot || narrowRest ? (
      <>
        {focusFoot}
        {narrowRest}
      </>
    ) : null;
  // 同一个数组里的卡按 key 认：焦点卡答完后原地变成「已回答」行，不会被重新挂载
  const cards: ReactElement[] = [
    ...sentQuestions.map((item) => questionCard(item, 'home-sent__card')),
    ...(focusQ ? [questionCard(focusQ, 'home-focus__card', focusCardTail)] : []),
  ];

  // 发送时按钮停用会丢焦点；失败后卡片还在，请求结束把焦点还给按钮，键盘用户不用从头来
  const doneRef = useRef<HTMLButtonElement | null>(null);
  const keepDoneFocus = useRef<boolean>(false);
  useEffect(() => {
    if (!isSubmitting && keepDoneFocus.current) {
      keepDoneFocus.current = false;
      doneRef.current?.focus();
    }
  }, [isSubmitting]);

  const handleActionDone = useCallback(async () => {
    if (!focusAction || isSubmitting || offline) return;
    keepDoneFocus.current = true;
    setIsSubmitting(true);
    setActionError(null);
    try {
      const ok = await onMarkActionHandled(focusAction.key, focusAction.pane, focusAction.title);
      if (!ok) {
        setActionError('发送失败');
      }
    } catch {
      setActionError('发送失败');
    } finally {
      setIsSubmitting(false);
    }
  }, [focusAction, isSubmitting, offline, onMarkActionHandled]);

  const handleNavInbox = () => {
    window.location.hash = '#inbox';
  };

  /** 打开待你决定页里的这一条（首页点开落到对应那一条，#1221） */
  const handleOpenInboxItem = (key: string) => {
    window.location.hash = `#inbox/${encodeURIComponent(key)}`;
  };

  /** 只有你交代的事里的一行在首页能直接「已处理」；领队的操作要求、发件箱里的不确定那几种只在待你决定页处理 */
  const canHandleHere = (item: HomeActionItem): boolean => !item.source || item.source === 'row';

  const computeWaited = (iso: string | null) => waitedSinceText(iso);

  return (
    <section className="home-todo" data-home-block="todo" aria-label="待办区">
      {isNarrow && totalAll > 0 ? (
        <h2 className="group-title home-group-title home-todo__title">待你处理 {totalAll}</h2>
      ) : null}
      {/* 1. 焦点卡片（已回答的题排在前面） */}
      {cards.length > 0 || focusAction ? (
        <section className="home-focus" aria-live="polite">
          {cards}
          {focusQ ? null : focusAction ? (
            <div className="home-focus__act">
              <span className="home-need">待办</span>
              <Text as="h2" className="home-hero">{focusAction.title}</Text>
              {focusAction.shownNow ? (
                <Text as="p" className="home-now">{focusAction.shownNow}</Text>
              ) : null}
              {focusAction.next ? (
                <p className="home-next">下一步：<Text as="span">{focusAction.next}</Text></p>
              ) : null}
              <div className="home-count">
                <p className="home-count__main">
                  第 {actions.indexOf(focusAction) + 1} 项待操作，共 {totalAct} 项
                </p>
              </div>
              {actionError ? <p className="home-act__error">{actionError}</p> : null}
              <div className="home-act-actions">
                {canHandleHere(focusAction) ? (
                  <button
                    type="button"
                    className="home-done"
                    data-home-done="1"
                    data-pane={focusAction.pane}
                    data-home-title={focusAction.title}
                    data-home-key={focusAction.key}
                    ref={doneRef}
                    disabled={offline || isSubmitting}
                    onClick={handleActionDone}
                  >
                    已处理
                  </button>
                ) : (
                  <button
                    type="button"
                    className="home-done home-done--link"
                    data-home-open-inbox={focusAction.inboxKey ?? focusAction.key}
                    onClick={() => handleOpenInboxItem(focusAction.inboxKey ?? focusAction.key)}
                  >
                    打开待你决定页 ›
                  </button>
                )}
                <a
                  className="home-chat"
                  href={isNarrow ? `#leads/${encodeURIComponent(focusAction.projectId)}` : `#workbench?ws=${encodeURIComponent(focusAction.projectId)}`}
                >
                  查看对话 ›
                </a>
              </div>
              {narrowRest}
            </div>
          ) : null}
        </section>
      ) : null}

      {/* 2. 其余待办项：手机已并进第一张卡作为最后一行；宽屏露 3 行加「全部 N 项 ›」（#1649） */}
      {!isNarrow && restItems.length > 0 ? (
        <section className="home-rest" aria-label="其余项">
          <h2 className="home-rest-h">其余 {restItems.length} 项</h2>
          <ul className="home-rest-list group">
            {restItems.slice(0, REST_SHOWN).map((item) => {
              const waited = 'fromAt' in item
                ? computeWaited(item.fromAt)
                : computeWaited(item.saidAt);
              const meta = waited
                ? `${item.projectName} · 已等待 ${waited}`
                : item.projectName;

              // 领队的操作要求、发件箱里的不确定那几种：点开落到待你决定页对应的那一条；
              // 你交代的事里的一行照旧在首页当场换成焦点卡片
              const openInInbox = 'saidAt' in item && !canHandleHere(item);
              return (
                <li key={item.key}>
                  <button
                    type="button"
                    className="home-rest-row group-row"
                    data-inbox="1"
                    data-home-rest-key={item.key}
                    onClick={() =>
                      openInInbox && 'inboxKey' in item
                        ? handleOpenInboxItem(item.inboxKey ?? item.key)
                        : setSelectedKey(item.key)
                    }
                  >
                    <Text as="span" className="home-rest-title">{item.title}</Text>
                    <Text as="span" className="home-rest-meta">{meta}</Text>
                  </button>
                </li>
              );
            })}
            {restItems.length > REST_SHOWN ? (
              <li>
                <button
                  type="button"
                  className="home-more group-row"
                  data-inbox="1"
                  onClick={handleNavInbox}
                >
                  全部 {totalAll} 项 ›
                </button>
              </li>
            ) : null}
          </ul>
        </section>
      ) : null}

    </section>
  );
}

export default HomeTodo;
