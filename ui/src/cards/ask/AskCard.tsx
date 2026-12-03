/**
 * 答题卡（种类 ask）：首页、待你决定、工作台三处用同一个组件
 * 三种状态：待答（展开）、已回答待确认、不回答（后两种收成一行）；对话框题只有选项按键。
 * 点选项当场发出（一个 POST），原位收成一行并留 5 秒撤回；窗口截止以后台给的为准。
 * 不变式：没有类型断言（as const 除外）。
 */

import { useCallback, useEffect, useId, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { ReactElement } from 'react';
import { acquireAnswerUndoGuard, releaseAnswerUndoGuard } from '../../api/version';
import {
  readAsk,
  readDialog,
  waitingMinutes,
} from './ask-model';
import type { AskView } from './ask-model';
import {
  clearPending,
  loadPending,
  makeRecord,
  postAnswer,
  postAnswerDialog,
  postDismiss,
  postFocus,
  withdrawItem,
  readReceipt,
  savePending,
  toldRestoreRecord,
  WITHDRAW_WINDOW_MS,
} from './ask-send';
import type { SendRecord } from './ask-send';
import { AnsweredRow, DismissedRow, SendingRow, TerminalRow } from './AskRows';
import { useNudge } from './useNudge';
import { useHookAnswer } from './useHookAnswer';
import { AskOpenCard } from './AskOpenCard';
import { clip, errorText, isUndelivered, safeId, useDeadlineTick } from './ask-util';
import { localCardKey, writeLocal } from './ask-local';
import type { WriteInHandle } from './WriteIn';
import './ask.css';

export interface AskCardProps {
  /** 提问的原样对象（lead.report.asks[*]）；对话框题时不传 */
  ask?: unknown;
  /** 对话框题的原样对象（lead.dialog）；提问时不传 */
  dialog?: unknown;
  /** 领队窗格 */
  pane: string;
  /** 项目名；工作台里可以不传 */
  projectName?: string;
  /** 第几个问题；对话框题没有给时写第 1 个 */
  order?: number;
  /** 断线：选项和发送停用，卡底写原因 */
  offline?: boolean;
  /** 项目编号：项目名点进项目页 */
  projectId?: string;
  /** 这张卡不再是展开的待答卡（已回答、不回答）时通知父级，父级把下一道题放到前面 */
  onSentChange?: (sent: boolean) => void;
  /**
   * 旧入参（首页、待你决定页传）：原来卡头另有一个「打开终端」。#1637 起「打开终端」只在卡底「⋯」里，
   * 各画面都一样（触屏、终端页签里不放），这个入参不再起作用，留着是为了画面不用跟着改。
   */
  showTerminal?: boolean;
  /** 画在终端页签里（钩子题）：不写「打开终端」，终端本身就是领队的界面 */
  inTerminal?: boolean;
  /** 催领队确认的按钮带上「（超过 30 分钟）」（工作台状态行；其余画面只写「催领队确认」） */
  nudgeWithAge?: boolean;
  /**
   * 题目字号（#1637，设计规范 1.4）：display 是 28（首页、待你决定，全屏唯一的大字），title 是 20（聊天页对话里，对话才是主角）。
   * 不传时按画面推：聊天页的两处（宽屏工作台、手机整页）都传 nudgeWithAge，终端页签传 inTerminal，这几处用 title，其余用 display。
   */
  titleSize?: 'display' | 'title';
  /** 一共几个问题：和 order 一起给时卡底写「i / N」 */
  total?: number;
  /** 卡底「查看对话 ›」的地址；不给就不写 */
  chatHref?: string;
}

/** 后台给的「不回答」时刻（毫秒）；没有或读不出就是 null，那一行不写时刻 */
function dismissedAtMs(at: string | null): number | null {
  const ms = at ? Date.parse(at) : Number.NaN;
  return Number.isNaN(ms) ? null : ms;
}

/** 450 毫秒内同一张卡上的点击不生效 */
const COOLDOWN_MS = 450;

type ClickKind = 'pick' | 'dismiss' | 'restore' | 'nudge';
type DismissView = 'server' | 'open' | 'dismissed';

export function AskCard(props: AskCardProps): ReactElement | null {
  const { ask, dialog } = props;
  const view: AskView | null = useMemo(() => (dialog !== undefined && dialog !== null ? readDialog(dialog) : readAsk(ask)), [ask, dialog]);
  if (!view) return null;
  return <AskCardBody {...props} view={view} />;
}

type BodyProps = Omit<AskCardProps, 'ask' | 'dialog'> & { view: AskView };

function AskCardBody({ view, pane, projectName, projectId, order, total, chatHref, titleSize, offline = false, onSentChange, nudgeWithAge = false, inTerminal = false }: BodyProps): ReactElement {
  const key = `${pane}|${view.askId}`;
  const cardKey = localCardKey(pane, view.title);
  const [main, setMain] = useState<SendRecord | null>(() => loadPending(key, 'main', Date.now()));
  const [dismissView, setDismissView] = useState<DismissView>(() => {
    const rec = loadPending(key, 'main', Date.now());
    return rec?.kind === 'restore' ? 'open' : 'server';
  });
  const [reanswer, setReanswer] = useState(false);
  const [localError, setLocalError] = useState<string | null>(null);
  const [undelivered, setUndelivered] = useState(false);
  const [restore, setRestore] = useState<{ text: string } | null>(null);
  const [lastLabel, setLastLabel] = useState<string | null>(null);
  const [focusFirst, setFocusFirst] = useState(0);
  /** 「打开终端」失败的原因：写在卡内，不动卡的状态 */
  const [terminalError, setTerminalError] = useState<string | null>(null);

  const writeRef = useRef<WriteInHandle>(null);
  const rowRef = useRef<HTMLElement>(null);
  const firstOptionRef = useRef<HTMLButtonElement>(null);
  const lastClickRef = useRef<Record<ClickKind, number>>({ pick: 0, dismiss: 0, restore: 0, nudge: 0 });
  const inflightRef = useRef<Promise<void> | null>(null);
  const withdrawingRef = useRef(false);
  const [withdrawing, setWithdrawing] = useState(false);
  const attemptRef = useRef<{ rec: SendRecord; run: () => Promise<unknown>; onFail?: () => void } | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const now = Date.now();
  const onNudgeError = useCallback((err: unknown) => setLocalError(errorText(err)), []);
  const nudge = useNudge(key, pane, view, now, onNudgeError);
  useDeadlineTick([main?.deadline ?? null]);
  const inWindow = main !== null && now < main.deadline;

  // 状态：谁在显示
  // 后台记着不回答的题（dismissed，#1768）也画在原位：刷新、换画面后仍是「不回答 · 恢复」
  const dismissed =
    dismissView === 'dismissed' ||
    (dismissView === 'server' && (main?.kind === 'dismiss' || (view.dismissed && main?.kind !== 'restore')));
  const sendingAnswer = main !== null && (main.kind === 'answer' || main.kind === 'dialog') && inWindow;
  const sentAnswer = main !== null && (main.kind === 'answer' || main.kind === 'dialog') && !inWindow;
  const serverAnswered = view.answered && !view.reasked;
  const showAnsweredRow = !dismissed && (sentAnswer || (serverAnswered && !(main?.kind === 'restore'))) && !reanswer;
  // 终端先答：后台给了原因的钩子题照实说（盖过已回答、发送中的显示）；过了时间，题就从看板上消失
  const terminalFirst = view.terminalFirst;
  const mode: 'open' | 'sending' | 'answered' | 'dismissed' | 'terminal' = dismissed
    ? 'dismissed'
    : terminalFirst !== null
      ? 'terminal'
      : sendingAnswer
        ? 'sending'
        : showAnsweredRow
          ? 'answered'
          : 'open';

  // 已回答或不回答的卡不再是展开的待答卡：父级据此把下一道题放到前面
  useEffect(() => {
    onSentChange?.(mode !== 'open');
  }, [mode, onSentChange]);

  const undoActive = (inWindow && mode !== 'terminal') || withdrawing;
  const undoGuardKey = `ask:${useId()}:${key}`;
  useLayoutEffect(() => {
    if (!undoActive) return;
    acquireAnswerUndoGuard(undoGuardKey);
    return () => releaseAnswerUndoGuard(undoGuardKey);
  }, [undoActive, undoGuardKey]);

  // 发出以后后台已记录回答：本地记录交给后台的数据
  useEffect(() => {
    if (main && main.kind === 'answer' && !inWindow && view.answered) {
      setLastLabel(main.label);
      setMain(null);
      clearPending(key, 'main');
    }
  }, [main, inWindow, view.answered, key]);

  // 收起后焦点留在这一行；撤回或失败后焦点回到第一个选项
  const prevMode = useRef(mode);
  useEffect(() => {
    if (prevMode.current === 'open' && mode !== 'open') rowRef.current?.focus();
    prevMode.current = mode;
  }, [mode]);

  useEffect(() => {
    if (focusFirst === 0) return;
    if (firstOptionRef.current) firstOptionRef.current.focus();
    else writeRef.current?.focus();
  }, [focusFirst]);

  const begin = useCallback(
    (rec: SendRecord, run: () => Promise<unknown>, onFail?: () => void) => {
      setMain(rec);
      savePending(key, rec);
      setLocalError(null);
      setUndelivered(false);
      setReanswer(false);
      attemptRef.current = { rec, run, onFail };
      const call = run();
      inflightRef.current = call.then(() => undefined, () => undefined);
      call.then(
        (res) => {
          const { deadline } = readReceipt(res);
          if (deadline === null) return;
          const updated = { ...rec, deadline };
          setMain((cur) => (cur && cur.itemId === rec.itemId ? updated : cur));
          savePending(key, updated);
        },
        (err: unknown) => {
          setMain((cur) => (cur && cur.itemId === rec.itemId ? null : cur));
          clearPending(key, 'main');
          lastClickRef.current.pick = 0;
          onFail?.();
          setLocalError(errorText(err));
          setUndelivered((rec.kind === 'answer' || rec.kind === 'dialog') && isUndelivered(err));
          if (rec.supplement) setRestore({ text: rec.supplement });
          setFocusFirst((n) => n + 1);
        },
      );
    },
    [key],
  );

  // 同一种点击 450 毫秒内只认第一下；不同的按钮（不回答与紧接着的恢复）互不影响
  const accept = useCallback(
    (kind: ClickKind): boolean => {
      if (offline) return false;
      const t = Date.now();
      if (t - lastClickRef.current[kind] < COOLDOWN_MS) return false;
      lastClickRef.current[kind] = t;
      return true;
    },
    [offline],
  );

  const replacing = view.answered || view.reasked;

  const pick = useCallback(
    (index: number) => {
      const opt = view.options[index];
      if (!opt || !accept('pick')) return;
      const t = Date.now();
      if (view.kind === 'dialog') {
        const rec = makeRecord('dialog', key, { label: opt.label }, t);
        begin(rec, () => postAnswerDialog({ pane, tool_id: view.askId, option: index, item_id: rec.itemId }));
        return;
      }
      const supplement = (writeRef.current?.getValue() ?? '').trim();
      writeLocal('draft', cardKey, null);
      const text = supplement ? `${opt.reply}。补充：${supplement}` : undefined;
      const rec = makeRecord('answer', key, { label: opt.label, supplement, replace: replacing }, t);
      begin(rec, () =>
        postAnswer({
          pane,
          ask_id: view.askId,
          item_id: rec.itemId,
          option: index,
          ...(text !== undefined ? { text } : {}),
          ...(replacing ? { replace: true } : {}),
        }),
      );
    },
    [accept, begin, cardKey, key, pane, replacing, view],
  );

  const submitText = useCallback(
    (text: string) => {
      if (!accept('pick')) return;
      writeLocal('draft', cardKey, null);
      const rec = makeRecord('answer', key, { label: clip(text), supplement: text, replace: replacing }, Date.now());
      begin(rec, () =>
        postAnswer({
          pane,
          ask_id: view.askId,
          item_id: rec.itemId,
          text,
          ...(replacing ? { replace: true } : {}),
        }),
      );
    },
    [accept, begin, cardKey, key, pane, replacing, view.askId],
  );

  const draftChanged = useCallback((text: string) => writeLocal('draft', cardKey, text), [cardKey]);

  const hook = useHookAnswer({ questions: view.hookQuestions, key, pane, askId: view.askId, accept, begin });

  const dismiss = useCallback(() => {
    if (!accept('dismiss')) return;
    // 不回答：没发出去的草稿一并清掉，不留给以后再出现的同题
    writeLocal('draft', cardKey, null);
    const said = view.advice
      ? `「${view.title}」我不回答，请按你的建议办。`
      : `「${view.title}」我不回答，请你自行决定。`;
    const rec = makeRecord('dismiss', key, { label: said }, Date.now());
    setDismissView('server');
    begin(
      rec,
      () => postDismiss({ pane, ask_id: view.askId }),
      () => setDismissView('open'),
    );
  }, [accept, begin, cardKey, key, pane, view]);

  // 恢复：题先回到待答；后台说这次给领队发了话（told_lead），卡顶才写「已告诉领队…」并可撤回（#1817）
  const restoreAsk = useCallback(() => {
    if (!accept('restore')) return;
    setDismissView('open');
    setMain(null);
    clearPending(key, 'main');
    setLocalError(null);
    postDismiss({ pane, ask_id: view.askId, undo: true }).then(
      (res) => setMain(toldRestoreRecord(key, res, Date.now())),
      (err: unknown) => {
        setDismissView('dismissed');
        setLocalError(errorText(err));
      },
    );
  }, [accept, key, pane, view.askId]);

  const withdraw = useCallback(() => {
    const rec = main;
    if (!rec || withdrawingRef.current) return;
    withdrawingRef.current = true;
    setWithdrawing(true);
    const isDismiss = rec.kind === 'dismiss' || rec.kind === 'restore';
    // 按同一个编号撤；后台拒绝才算没撤成
    (isDismiss
      ? postDismiss({ pane, ask_id: view.askId, undo: rec.kind === 'dismiss' })
      : withdrawItem({ pane, id: rec.itemId }, inflightRef.current, 'undo')
    )
      .then(
        () => {
          withdrawingRef.current = false;
          setWithdrawing(false);
          setMain(null);
          clearPending(key, 'main');
          if (rec.kind === 'dismiss') return setDismissView('open');
          if (rec.kind === 'restore') return setDismissView('dismissed');
          if (rec.supplement) setRestore({ text: rec.supplement });
          setReanswer(rec.replace);
          setFocusFirst((n) => n + 1);
        },
        () => {
          // 过了撤回窗口：答案已经发出，卡片按已发出显示，不显示成已撤回
          withdrawingRef.current = false;
          setWithdrawing(false);
          const ended = { ...rec, deadline: Date.now() };
          setMain((cur) => (cur && cur.itemId === rec.itemId ? ended : cur));
          savePending(key, ended);
          setNotice('已过撤回时限，已发出');
        },
      );
  }, [key, main, pane, view.askId]);

  // 重试：同一个条目编号再发一次（上一次若其实已到，后台按编号只算一次）
  const retryUndelivered = useCallback(() => {
    const last = attemptRef.current;
    if (!last || offline) return;
    const now = Date.now();
    begin({ ...last.rec, at: now, deadline: now + WITHDRAW_WINDOW_MS }, last.run, last.onFail);
  }, [begin, offline]);

  const startReanswer = useCallback(() => {
    nudge.withdrawPending().then((ok) => {
      if (!ok) setLocalError('催领队确认的提醒已发出，无法撤回');
    });
    setReanswer(true);
    setFocusFirst((n) => n + 1);
  }, [nudge]);

  /**
   * 打开终端：只发 /api/focus 聚焦提问的领队窗格，不往窗格里发字。
   * 卡和页面都不变（不收起、不改地址、不算回答），失败只在卡内写原因。
   */
  const openTerminal = useCallback(() => {
    if (!pane) return;
    setTerminalError(null);
    postFocus({ pane }).catch((err: unknown) => setTerminalError(errorText(err)));
  }, [pane]);

  // ── 收起的行 ─────────────────────────────────────────
  if (mode === 'terminal' && terminalFirst !== null) {
    return <TerminalRow title={view.title} reason={terminalFirst} offline={offline} rowRef={rowRef} />;
  }

  if (mode === 'dismissed') {
    const sending = main?.kind === 'dismiss' && inWindow;
    return (
      <DismissedRow
        title={view.title}
        said={view.advice ? '请领队按建议办' : '请领队自行决定'}
        sentAt={main?.kind === 'dismiss' ? main.at : dismissedAtMs(view.dismissedAt)}
        sending={sending}
        offline={offline}
        rowRef={rowRef}
        onWithdraw={withdraw}
        onRestore={restoreAsk}
      />
    );
  }

  const answerLabel = main?.label ?? lastLabel;
  if (mode === 'sending' && main) {
    return (
      <SendingRow
        title={view.title}
        verb={main.kind === 'dialog' && view.hookQuestions === null ? '选择' : '回答'}
        label={main.label}
        at={main.at}
        offline={offline}
        rowRef={rowRef}
        onWithdraw={withdraw}
      />
    );
  }

  if (mode === 'answered') {
    const minutes = waitingMinutes(view, now) ?? (main ? Math.floor((now - main.at) / 60000) : null);
    const answerText = view.answeredText ?? answerLabel;
    const waiting = view.answered;
    const stateWord = waiting ? '已回答，待领队确认' : '○ 待领队确认';
    return (
      <AnsweredRow
        title={view.title}
        question={view.question}
        answerText={answerText}
        confirming={waiting}
        stateWord={stateWord}
        deliveredAt={view.answeredAt ?? (main ? new Date(main.at).toISOString() : null)}
        waitedMinutes={minutes}
        showNudge={minutes !== null && minutes >= 30}
        nudgeWithAge={nudgeWithAge}
        nudgePending={nudge.pending}
        nudgeLocked={nudge.locked}
        notice={notice}
        offline={offline}
        rowRef={rowRef}
        onReanswer={startReanswer}
        onNudge={() => accept('nudge') && nudge.send()}
      />
    );
  }

  // ── 展开的卡 ─────────────────────────────────────────
  return (
    <AskOpenCard
      view={view}
      pane={pane}
      projectName={projectName}
      projectId={projectId}
      cardKey={cardKey}
      inTerminal={inTerminal}
      titleSize={titleSize ?? (nudgeWithAge || inTerminal ? 'title' : 'display')}
      ordinal={order ?? (view.kind === 'dialog' ? 1 : null)}
      total={order !== undefined && total !== undefined && total >= order ? total : null}
      chatHref={chatHref}
      reanswer={reanswer}
      restoreRec={main?.kind === 'restore' ? main : null}
      inWindow={inWindow}
      localError={localError}
      terminalError={terminalError}
      undelivered={undelivered}
      onRetry={retryUndelivered}
      offline={offline}
      restore={restore}
      writeRef={writeRef}
      firstOptionRef={firstOptionRef}
      writeId={safeId(key)}
      onPick={pick}
      hook={hook}
      onSubmitText={submitText}
      onDraftChange={draftChanged}
      onDismiss={dismiss}
      onOpenTerminal={openTerminal}
      onWithdraw={withdraw}
      onCollapse={() => setReanswer(false)}
    />
  );
}

export default AskCard;
