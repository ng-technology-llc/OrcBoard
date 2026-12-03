/**
 * 工作台两块（`cards/` 答题卡块与 `conversation/timeline/` 对话时间线块）共用的卡数据与画法（#1197）。
 * 两块住在各自的目录里、互不引用（`Workbench.tsx` 的接口约定），所以共用的东西放这里：
 * - `buildCards()`：从项目和领队算出有哪些卡、卡的先后，以及按题的时刻插进时间线用的数据；
 * - `renderCard()`：画一张卡（完整的卡，或时间线里那一行摘要）；
 * - `useCardState()`：两块各自要用的小状态（处理过的待操作项、催办回显）。
 * 挂点（`data-block` 的 section、提醒条）由各块自己给。不变式：除 as const 外没有类型断言。
 */

import React, { useEffect, useMemo, useState } from 'react';
import type { CardRenderOptions, WaitingCard, WorkbenchActions, WorkbenchCardsData } from './cards/types';
import { isAnsweredAsk, isProject, parseActionRows, parseRawAsks, readProp, readString } from './cards/parseData';
import { countProjectAsking, countProjectAction } from '../../model/counts';
import { AskCard } from '../../cards/ask/AskCard';
import { ActionItemCard } from './cards/ActionItemCard';
import { Text } from '../../parts/Text';
import { handledAtFor, useHandledStore, type HandledRecord } from '../../parts/handled/handled';

/**
 * 领队提这道题的时刻（`from_at`）。题上没有这个字段时返回 null——卡照样出现在提醒条里，
 * 但不插进对话的时间点：不能拿领队最后一条往来的时刻顶，那会把卡排到整条记录流后面去（#1197）。
 */
export function cardTime(raw: unknown): string | null {
  return readString(raw, 'from_at') ?? null;
}

function atMs(iso: string | null | undefined): number | null {
  if (!iso) return null;
  const t = Date.parse(iso);
  return Number.isNaN(t) ? null : t;
}

function askIdOf(raw: unknown, title: string): string {
  return (
    readString(raw, 'card_key') ??
    readString(raw, 'ask_id') ??
    readString(raw, 'id') ??
    title
  );
}

/**
 * 算出这个项目现在的卡（#1197，照 `docs/design/lead-desk.md` 的「对话按时间排与输入框上方固定提醒条」）：
 * - `waitingCards`：待处理的题（终端对话框题、待答题，不含待办），提醒条按这个顺序前后切换；
 * - `timelineCards`：时间线里按题的时刻排的卡（含已回答的；没有 `at` 的卡拿不到位置，只在提醒条里出现）。
 */
export function buildCards(project: unknown): WorkbenchCardsData {
  const lead = readProp(project, 'lead'); // copy-ok: 数据来源字段值
  const projectId = readString(project, 'id') ?? '';
  const projectName = readString(project, 'name') ?? projectId;
  const pane = readString(lead, 'pane') ?? `${projectId}:lead`; // copy-ok: 数据来源字段值

  const actionItems = parseActionRows(project);
  const rawAsks = parseRawAsks(lead);

  const dialog = readProp(lead, 'dialog');
  const dialogQuestion = readString(dialog, 'question');
  const dialogToolId = readString(dialog, 'tool_id');
  const hasValidDialog = Boolean(dialogQuestion && dialogToolId);

  const askingCount = countProjectAsking(isProject(project) ? project : undefined);
  const actionCount = countProjectAction(isProject(project) ? project : undefined);

  const leadStatus = readString(lead, 'status');
  const blocked = leadStatus === 'blocked' && askingCount > 0;

  const waitingCards: WaitingCard[] = [];
  let orderNum = 1;

  if (hasValidDialog && dialogQuestion) {
    waitingCards.push({
      kind: 'dialog',
      key: `dialog:${dialogToolId}`,
      title: dialogQuestion,
      prefix: `待你回答 ${askingCount}`,
      dialog,
      order: orderNum++,
      at: cardTime(dialog),
    });
  }

  for (const ask of rawAsks) {
    // 已答待确认的题（awaiting_confirm）不进提醒条和翻页，提醒条的数与翻页同口径（#1770）
    const isAnswered = isAnsweredAsk(ask);
    // 选了不回答的题（dismissed，#1768）不进提醒条；它在时间线里原位写「不回答 · 恢复」
    if (isAnswered || readProp(ask, 'dismissed') === true) continue;
    const askTitle = readString(ask, 'question') ?? readString(ask, 'title') ?? '（没有标题）';
    waitingCards.push({
      kind: 'ask',
      key: `ask:${askIdOf(ask, askTitle)}`,
      title: askTitle,
      prefix: `待你回答 ${askingCount}`,
      ask,
      order: orderNum++,
      at: cardTime(ask),
    });
  }

  // 待办不进提醒条，和手机一致：待办卡只在对话里按时刻出现，面板「需求」段照旧列出
  const timelineCards: WaitingCard[] = [];
  let timelineOrder = 1;

  if (hasValidDialog && dialogQuestion) {
    timelineCards.push({
      kind: 'dialog',
      key: `dialog:${dialogToolId}`,
      title: dialogQuestion,
      prefix: `待你回答 ${askingCount}`,
      dialog,
      order: timelineOrder++,
      at: cardTime(dialog),
    });
  }

  for (const ask of rawAsks) {
    const isAnswered = isAnsweredAsk(ask);
    const askTitle = readString(ask, 'question') ?? readString(ask, 'title') ?? '（没有标题）';
    timelineCards.push({
      kind: 'ask',
      key: `ask:${askIdOf(ask, askTitle)}`,
      title: askTitle,
      prefix: isAnswered ? '已回答' : readProp(ask, 'dismissed') === true ? '不回答' : `待你回答 ${askingCount}`,
      ask,
      order: timelineOrder++,
      at: cardTime(ask),
    });
  }

  for (const act of actionItems) {
    timelineCards.push({
      kind: 'action',
      key: `action:${act.id}`,
      title: act.title,
      prefix: `待办 ${actionCount}`,
      action: act,
      at: act.since ?? null,
    });
  }

  timelineCards.sort((a, b) => (atMs(a.at) ?? Number.POSITIVE_INFINITY) - (atMs(b.at) ?? Number.POSITIVE_INFINITY));

  return { waitingCards, timelineCards, askingCount, actionCount, blocked, pane, projectName };
}

/** 时间线里那一行摘要：点它把焦点交回提醒条处展开的同一张卡（#118） */
export function SummaryLine({
  card,
  onClick,
}: {
  card: WaitingCard;
  onClick?: () => void;
}): React.JSX.Element {
  return (
    <div className="lp-timeline-summary" data-timeline-summary={card.key}>
      <button
        type="button"
        className="link lp-timeline-summary-btn"
        data-remind-focus={card.key}
        onClick={onClick}
      >
        <strong className="lp-timeline-summary-k">{card.prefix}</strong> ·{' '}
        <Text className="lp-timeline-summary-t">{card.title}</Text>
      </button>
    </div>
  );
}

/** 画一张卡。挂点由调用方给：这里只画卡本身（外加时间线摘要需要的那层壳） */
export function renderCard(
  card: WaitingCard,
  data: WorkbenchCardsData,
  actions: WorkbenchActions,
  offline: boolean,
  opts: CardRenderOptions = {},
): React.JSX.Element | null {
  if (opts.summarized) return <SummaryLine key={card.key} card={card} onClick={opts.onSummarizeClick} />;
  if (card.kind === 'dialog' && card.dialog) {
    return (
      <div key={card.key} data-testid="ask-slot" className="overview-answer lead-answer-card">
        <AskCard
          dialog={card.dialog}
          pane={data.pane}
          projectName={data.projectName}
          order={card.order}
          offline={offline}
          nudgeWithAge
        />
      </div>
    );
  }
  if (card.kind === 'ask' && card.ask) {
    return (
      <div key={card.key} data-testid="ask-slot" className="overview-answer lead-answer-card">
        <AskCard
          ask={card.ask}
          pane={data.pane}
          projectName={data.projectName}
          order={card.order}
          offline={offline}
          nudgeWithAge
        />
      </div>
    );
  }
  if (card.kind === 'action' && card.action) {
    const act = card.action;
    const handledAt = handledAtFor(actions.handledActions, act.key, act.sig);
    return (
      <ActionItemCard
        key={card.key}
        item={act}
        offline={offline}
        handled={handledAt !== null}
        handledAt={handledAt}
        onHandled={act.handleable ? actions.onHandled : undefined}
        onUndo={actions.onUndo}
      />
    );
  }
  return null;
}

/** 两块各自要的小状态：处理过的待操作项、催办回显 */
export function useCardState(): WorkbenchActions & { hasNudgeMessage: boolean } {
  // 「已处理」与待你决定页同一份记录（parts/handled，同一个存储键）：在哪一处点，另一处也算已处理（#1508）
  const { handled, markHandled, undoHandled } = useHandledStore();
  const [hasNudgeMessage, setHasNudgeMessage] = useState<boolean>(false);

  useEffect(() => {
    const checkNudge = () => {
      if (typeof window === 'undefined') return;
      const keys = Object.keys(sessionStorage);
      setHasNudgeMessage(keys.some((k) => k.startsWith('ask-pending:') && k.endsWith('#nudge')));
    };
    checkNudge();
    window.addEventListener('storage', checkNudge);
    const interval = setInterval(checkNudge, 500);
    return () => {
      window.removeEventListener('storage', checkNudge);
      clearInterval(interval);
    };
  }, []);

  return { handledActions: handled, onHandled: markHandled, onUndo: undoHandled, hasNudgeMessage };
}

/** 待处理的卡里没被「已处理」掉的那些（提醒条只列这些） */
export function useOpenCards(data: WorkbenchCardsData, handled: ReadonlyMap<string, HandledRecord>): WaitingCard[] {
  return useMemo(
    () =>
      data.waitingCards.filter(
        (c) => c.kind !== 'action' || !c.action || handledAtFor(handled, c.action.key, c.action.sig) === null,
      ),
    [data.waitingCards, handled],
  );
}
