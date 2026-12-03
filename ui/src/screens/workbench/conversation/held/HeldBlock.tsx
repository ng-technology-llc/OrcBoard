import React, { useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { BOARD_QUERY_KEY, useBoard } from '../../../../api/board';
import { getDraft, setDraft, setQuote } from '../../../../api/drafts';
import { composeHoldAction } from '../../../../actions/compose-hold';
import { outboxAbandonAction } from '../../../../actions/outbox-abandon';
import { outboxConfirmAction } from '../../../../actions/outbox-confirm';
import { outboxRetryAction } from '../../../../actions/outbox-retry';
import { useAction } from '../../../../actions/useAction';
import { composeUndoAction } from './actions';
import { HeldItemView } from './HeldItemView';
import { HELD_TEXT_MAX, heldItemsOf, shownText, splitQuote, type HeldAction, type HeldItem } from './view';
import './held.css';

export interface HeldBlockProps {
  ws: string;
}

/**
 * 工作台「待送达、撤回、未送达」块：发给领队的话在发件箱里的现状。
 * 每条是对话里自己这一侧的一条消息，不另起列表、不加标题；状态和动作写在消息下面一行。
 * 只经看板数据（lead.held.items）和动作取数、操作；失败写在出错的那条旁边，不弹浮条。
 */
export function HeldBlock({ ws }: HeldBlockProps): React.JSX.Element | null {
  const { data: board, isDisconnected } = useBoard();
  const queryClient = useQueryClient();
  const offline = Boolean(isDisconnected);
  const project = board?.board?.projects.find((p) => p.id === ws || p.name === ws);
  const lead = project?.lead ?? null;
  const items = heldItemsOf(lead, ws, lead?.held?.items);

  /** 本页已确认做成、看板还没追上的：撤回或放弃的条目先隐藏，保存的新正文先显示 */
  const [gone, setGone] = useState<Record<string, true>>({});
  const [edited, setEdited] = useState<Record<string, { text: string; base: string }>>({});
  const [busyId, setBusyId] = useState<string | null>(null);
  const [note, setNote] = useState<string>('');

  const opts = { isOffline: offline };
  const hold = useAction(composeHoldAction, opts);
  const undo = useAction(composeUndoAction, opts);
  const retry = useAction(outboxRetryAction, opts);
  const confirm = useAction(outboxConfirmAction, opts);
  const abandon = useAction(outboxAbandonAction, opts);

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: BOARD_QUERY_KEY });
  };
  const hide = (id: string) => setGone((prev) => ({ ...prev, [id]: true }));

  /** 动作失败：原因写在块里这一行，不弹浮条 */
  const fail = (label: string, message: string | null) => {
    setNote(`${label}：${message ?? '请求失败'}`);
  };

  const offlineReason = hold.disabledReason ?? '无法连接看板服务，暂不能操作';

  const onAction = async (action: HeldAction, item: HeldItem) => {
    setNote('');
    setBusyId(item.id);
    try {
      if (action === 'withdraw') {
        const r = await hold.run({ pane: item.pane, op: 'withdraw', id: item.id });
        if (r === undefined) fail('未撤回', hold.errorMessage);
        else hide(item.id);
      } else if (action === 'undo') {
        const r = await undo.run({ id: item.id });
        if (r === undefined) fail('未撤回', undo.errorMessage);
        else hide(item.id);
      } else if (action === 'retry') {
        const r = await retry.run({ id: item.id });
        if (r === undefined) fail('未重发', retry.errorMessage);
      } else if (action === 'confirm') {
        const r = await confirm.run({ id: item.id });
        if (r === undefined) fail('未确认', confirm.errorMessage);
      } else if (action === 'abandon') {
        const r = await abandon.run({ id: item.id });
        if (r === undefined) fail('未放弃', abandon.errorMessage);
        else hide(item.id);
      } else if (action === 'putback') {
        // 先把话放回输入框，再放弃这一条；放弃不成功时话也不会丢
        const pane = lead?.pane ?? item.pane;
        const parts = splitQuote(shownText(item, edited));
        const existing = getDraft(pane);
        setDraft(pane, existing.trim() === '' ? parts.words : `${existing}\n\n${parts.words}`);
        if (parts.quote !== '') setQuote(pane, parts.quote);
        const r = await abandon.run({ id: item.id });
        if (r === undefined) fail('已放回输入框，这一条未清除', abandon.errorMessage);
        else hide(item.id);
      }
    } finally {
      setBusyId(null);
      refresh();
    }
  };

  const onSave = async (item: HeldItem, text: string): Promise<boolean> => {
    setNote('');
    const was = shownText(item, edited);
    if (text.trim() === '') {
      // 改成空就是撤回这一条
      const r = await hold.run({ pane: item.pane, op: 'withdraw', id: item.id });
      if (r === undefined) {
        fail('未撤回', hold.errorMessage);
        return false;
      }
      hide(item.id);
      refresh();
      return true;
    }
    if (text === was) return true;
    if (text.length > HELD_TEXT_MAX) {
      setNote(`超过 ${HELD_TEXT_MAX} 字，未修改，也未截断`);
      return false;
    }
    setBusyId(item.id);
    const r = await hold.run({ pane: item.pane, op: 'edit', id: item.id, text });
    setBusyId(null);
    if (r === undefined) {
      fail('未修改', hold.errorMessage);
      return false;
    }
    setEdited((prev) => ({ ...prev, [item.id]: { text, base: item.text } }));
    refresh();
    return true;
  };

  const visible = items.filter((it) => !gone[it.id]);
  if (visible.length === 0) return null;

  const queued = lead?.status === 'working' && visible.some((it) => it.status === 'held_for_idle');

  return (
    <div className="held" aria-label="发给领队的话">
      <ol className="held__list">
        {visible.map((item) => (
          <HeldItemView
            key={item.id}
            item={item}
            text={shownText(item, edited)}
            offline={offline}
            busy={busyId === item.id}
            offlineReason={offlineReason}
            onAction={(a, it) => void onAction(a, it)}
            onSave={onSave}
          />
        ))}
      </ol>
      {queued ? <p className="held__queue">领队工作中，待送达的话排在当前步骤之后送达</p> : null}
      {note ? <p className="held__error">{note}</p> : null}
    </div>
  );
}

export default HeldBlock;
