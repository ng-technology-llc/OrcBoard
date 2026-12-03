/**
 * 远程 agent 详情侧栏的屏幕选项块（#2620）：行里带 dialog（#2618）时画在屏幕区（TerminalPane）上方。
 *
 * • 只照后台给的 dialog 画题目与选项按钮，页面不自己解析屏幕。
 * • 点选项调 actions/answer-dialog（pane、tool_id、option、item_id），原位收成领队答题卡同一行的 SendingRow，
 *   给 5 秒撤回窗口（WITHDRAW_WINDOW_MS），5 秒内点「撤回」调 /api/compose/undo 恢复选项；
 *   到点未撤回时撤回键消失，保持收起的一行直到下一轮看板去掉 dialog。
 * • 接口回 409「问题已更新」（AnswerConflict）时按钮区换成「屏幕上的题已经变了，等下一轮刷新。」。
 * • 不变式：没有类型断言（as const 除外）；后台字符串经 parts/Text。
 */

import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState, type ReactElement } from 'react';
import { answerDialogAction } from '../../actions/answer-dialog';
import { ApiError } from '../../api/client';
import type { Agent } from '../../api/types';
import { acquireAnswerUndoGuard, releaseAnswerUndoGuard } from '../../api/version';
import { SendingRow } from '../../cards/ask/AskRows';
import {
  clearPending,
  loadPending,
  makeRecord,
  readReceipt,
  savePending,
  withdrawItem,
  WITHDRAW_WINDOW_MS,
  type SendRecord,
} from '../../cards/ask/ask-send';
import { errorText, useDeadlineTick } from '../../cards/ask/ask-util';
import '../../cards/ask/ask.css';
import { Text } from '../../parts/Text';
import { TimeText } from '../../parts/words/TimeText';

export type RemoteDialogData = NonNullable<Agent['dialog']>;

export interface RemoteDialogProps {
  /** 远程窗格号（如 macbook-pro/w2:p4） */
  pane: string;
  /** 远程行上的 dialog（#2618）；缺失或没有选项时不渲染 */
  dialog: RemoteDialogData | null | undefined;
  /** 看板断线：按钮停用 */
  offline?: boolean;
  /** 所在机器连不上等不可发送原因：有值时按钮停用并在块内写明 */
  unavailable?: string;
}

const COOLDOWN_MS = 450;
const CHANGED_NOTE = '屏幕上的题已经变了，等下一轮刷新。'; // copy-ok: 单子「要做的」原文（#2620）

function isUsableDialog(dialog: RemoteDialogData | null | undefined): dialog is RemoteDialogData {
  return Boolean(dialog && dialog.tool_id.trim() && dialog.question.trim() && dialog.options.length > 0);
}

function isConflictError(err: unknown): boolean {
  return err instanceof ApiError && (err.code === 'AnswerConflict' || (err.status === 409 && !err.code));
}

export function RemoteDialog({ pane, dialog, offline = false, unavailable }: RemoteDialogProps): ReactElement | null {
  if (!pane || !isUsableDialog(dialog)) return null;
  return (
    <RemoteDialogBody
      key={`${pane}|${dialog.tool_id}`}
      pane={pane}
      dialog={dialog}
      offline={offline}
      unavailable={unavailable}
    />
  );
}

function RemoteDialogBody({
  pane,
  dialog,
  offline,
  unavailable,
}: {
  pane: string;
  dialog: RemoteDialogData;
  offline: boolean;
  unavailable?: string;
}): ReactElement {
  const key = `remote:${pane}|${dialog.tool_id}`;
  const [main, setMain] = useState<SendRecord | null>(() => loadPending(key, 'main', Date.now()));
  const [conflicted, setConflicted] = useState(false);
  const [localError, setLocalError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [withdrawing, setWithdrawing] = useState(false);
  const [focusFirst, setFocusFirst] = useState(0);

  const optionIdBase = useId();
  const guardId = useId();
  const rowRef = useRef<HTMLElement>(null);
  const firstOptionRef = useRef<HTMLButtonElement>(null);
  const lastClickRef = useRef(0);
  const seqRef = useRef(0);
  const inflightRef = useRef<Promise<void> | null>(null);
  const withdrawingRef = useRef(false);
  // 记录请求本身已失败（含 409）的条目编号，避免并发撤回失败时把它写回已发出行
  const failedIdsRef = useRef(new Set<string>());

  const now = Date.now();
  useDeadlineTick([main?.deadline ?? null]);
  const inWindow = main !== null && now < main.deadline;
  const mode: 'open' | 'sending' | 'sent' = main === null ? 'open' : inWindow ? 'sending' : 'sent';

  const undoActive = inWindow || withdrawing;
  const undoGuardKey = `remote-dialog:${guardId}:${key}`;
  useLayoutEffect(() => {
    if (!undoActive) return;
    acquireAnswerUndoGuard(undoGuardKey);
    return () => releaseAnswerUndoGuard(undoGuardKey);
  }, [undoActive, undoGuardKey]);

  const prevMode = useRef(mode);
  useEffect(() => {
    if (prevMode.current === 'open' && mode !== 'open') rowRef.current?.focus();
    prevMode.current = mode;
  }, [mode]);

  useEffect(() => {
    if (focusFirst === 0) return;
    firstOptionRef.current?.focus();
  }, [focusFirst]);

  const unavailableReason = unavailable?.trim() ? unavailable : null;
  const disabled = offline || unavailableReason !== null;

  const pick = useCallback(
    (index: number) => {
      const opt = dialog.options[index];
      if (!opt || disabled) return;
      const t = Date.now();
      if (t - lastClickRef.current < COOLDOWN_MS) return;
      lastClickRef.current = t;

      const seq = (seqRef.current += 1);
      const base = makeRecord('dialog', key, { label: opt.label }, t);
      const rec: SendRecord = {
        ...base,
        itemId: seq === 1 ? base.itemId : `${base.itemId}-${seq}`,
        // /api/answer-dialog 回包不带截止时刻，按答题卡同一个 5 秒撤回窗口计
        deadline: t + WITHDRAW_WINDOW_MS,
      };
      setMain(rec);
      savePending(key, rec);
      setLocalError(null);
      setNotice(null);
      setConflicted(false);

      const run = answerDialogAction.run;
      if (!run) return;
      const call = run({
        pane,
        tool_id: dialog.tool_id,
        option: index,
        item_id: rec.itemId,
      });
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
          failedIdsRef.current.add(rec.itemId);
          setMain((cur) => (cur && cur.itemId === rec.itemId ? null : cur));
          clearPending(key, 'main');
          lastClickRef.current = 0;
          if (isConflictError(err)) {
            setConflicted(true);
            setLocalError(null);
            return;
          }
          setLocalError(errorText(err));
          setFocusFirst((n) => n + 1);
        },
      );
    },
    [dialog.options, dialog.tool_id, disabled, key, pane],
  );

  const withdraw = useCallback(() => {
    const rec = main;
    if (!rec || withdrawingRef.current) return;
    withdrawingRef.current = true;
    setWithdrawing(true);
    withdrawItem({ pane, id: rec.itemId }, inflightRef.current, 'undo').then(
      () => {
        withdrawingRef.current = false;
        setWithdrawing(false);
        setMain(null);
        clearPending(key, 'main');
        lastClickRef.current = 0;
        setFocusFirst((n) => n + 1);
      },
      () => {
        withdrawingRef.current = false;
        setWithdrawing(false);
        if (failedIdsRef.current.has(rec.itemId)) return;
        const ended = { ...rec, deadline: Date.now() };
        setMain((cur) => (cur && cur.itemId === rec.itemId ? ended : cur));
        savePending(key, ended);
        setNotice('已过撤回时限，已发出');
      },
    );
  }, [key, main, pane]);

  if (mode === 'sending' && main) {
    return (
      <section className="detail-remote-dialog" data-testid="remote-dialog" aria-label="屏幕选项">
        <SendingRow
          title={dialog.question}
          verb="选择"
          label={main.label}
          at={main.at}
          offline={offline}
          rowRef={rowRef}
          onWithdraw={withdraw}
        />
      </section>
    );
  }

  if (mode === 'sent' && main) {
    return (
      <section className="detail-remote-dialog" data-testid="remote-dialog" aria-label="屏幕选项">
        <article
          ref={rowRef}
          className={`ask-card ask-row${offline ? ' ask-card--offline' : ''}`}
          data-state="sent"
          tabIndex={-1}
        >
          <Text as="h3" className="ask-row__title">{dialog.question}</Text>
          <p className="ask-row__meta">
            <span className="ask-row__said">已选择「<Text>{main.label}</Text>」</span>
            <span className="ask-row__state">○ 待送达</span>
            <TimeText at={main.at} className="ask-row__time" />
            {notice ? <span className="ask-row__wait" role="status">{notice}</span> : null}
          </p>
        </article>
      </section>
    );
  }

  return (
    <section className="detail-remote-dialog" data-testid="remote-dialog" aria-label="屏幕选项">
      <article
        className={`ask-card ask-card--title${disabled ? ' ask-card--offline' : ''}`}
        data-state="open"
        data-kind="dialog"
      >
        <header className="ask-head">
          <span className="ask-head__word">待你回答</span>
          {dialog.header ? <span className="ask-head__tag"><Text>{dialog.header}</Text></span> : null}
        </header>
        <Text as="h3" className="ask-title">{dialog.question}</Text>
        {conflicted ? (
          <p className="ask-note" role="status">{CHANGED_NOTE}</p>
        ) : (
          <div className="ask-options">
            {dialog.options.map((opt, index) => {
              const hasDesc = opt.description.trim() !== '';
              return (
                <button
                  key={`${index}-${opt.label}`}
                  ref={index === 0 ? firstOptionRef : undefined}
                  type="button"
                  className="ask-opt"
                  aria-label={hasDesc ? opt.label : undefined}
                  aria-describedby={hasDesc ? `${optionIdBase}-opt-${index}` : undefined}
                  disabled={disabled}
                  onClick={() => pick(index)}
                >
                  <Text className="ask-opt__label">{opt.label}</Text>
                  {hasDesc ? (
                    <span id={`${optionIdBase}-opt-${index}`} className="ask-opt__desc">
                      <Text>{opt.description}</Text>
                    </span>
                  ) : null}
                </button>
              );
            })}
          </div>
        )}
        {localError ? (
          <p className="ask-error" role="alert">
            <Text>{localError}</Text>
          </p>
        ) : null}
        {unavailableReason ? (
          <p className="ask-note">
            <Text>{unavailableReason}</Text>
          </p>
        ) : null}
        {offline ? <p className="ask-offline">无法连接看板服务，暂不能发送</p> : null}
      </article>
    </section>
  );
}

export default RemoteDialog;
