import React, { useEffect, useRef, useState } from 'react';
import { bringIntoView, useKeepInView } from '../../../../parts/compose';
import { useSoftKeyboardState } from '../../../../ui/softKeyboardContext';
import { useQueryClient } from '@tanstack/react-query';
import { BOARD_QUERY_KEY } from '../../../../api/board';
import { composeHoldAction } from '../../../../actions/compose-hold';
import { useAction } from '../../../../actions/useAction';
import { HELD_TEXT_MAX, type HeldItem } from './view';
import './held.css';

export interface HeldRowProps {
  item: HeldItem;
  offline: boolean;
  /** 这条话在对话里的正文（和记录里的一样，编辑时换成输入框） */
  body: React.ReactNode;
}

/** 组字中的回车是选字，不发送 */
function isComposingKey(e: React.KeyboardEvent<HTMLTextAreaElement>): boolean {
  return e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229;
}

/**
 * 手机对话里「待送达」那一行的「改」「撤」（#1569 裁定）。时间线只管画，这里管动作：
 * 接口和 1440 发件箱块（HeldBlock）一样——compose-hold 的 edit 和 withdraw。
 * 只用于还在等领队空闲的话（held_for_idle）；回车保存，Shift+回车换行，Esc 取消。失败写在这一行里。
 */
export function HeldRow({ item, offline, body }: HeldRowProps): React.JSX.Element {
  const queryClient = useQueryClient();
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState(item.text);
  const [note, setNote] = useState('');
  const hold = useAction(composeHoldAction, { isOffline: offline });
  const fieldRef = useRef<HTMLTextAreaElement | null>(null);
  // 屏幕键盘弹起、窗口变矮时把编辑框带回视野：对话列表贴底，不带的话编辑框会被滚到列表上方看不见（#934 G5，#1200）
  useKeepInView(() => fieldRef.current, [editing]);
  // 对话列表贴底：窗口变矮后，消息列表和手机对话区各有一个 ResizeObserver 把列表滚回底部（MessageList、PhoneConversationView），
  // 它们在 requestAnimationFrame 之后、同一帧的排版完成时才跑，会把刚带回来的编辑框又滚走。
  // 所以这里也盯列表的尺寸：观察者按创建先后回调，这一个开始编辑时才建、排在它们后面，等它们滚完再把编辑框带回来；
  // 滚动随后让列表记成「没停在底部」，贴底不会再动
  useEffect(() => {
    const field = fieldRef.current;
    if (!editing || !field || typeof ResizeObserver === 'undefined') return undefined;
    const list = field.closest<HTMLElement>('[data-testid="message-list"]');
    if (!list) return undefined;
    const bring = () => {
      if (field.isConnected && document.activeElement === field) bringIntoView(field);
    };
    const observer = new ResizeObserver(bring);
    observer.observe(list);
    return () => observer.disconnect();
  }, [editing]);
  // 触屏上键盘状态一变，手机对话区在自己的布局效果里把列表滚回底部（PhoneConversationView，#1352），这时列表尺寸未必再变。
  // 普通效果排在同一次提交的所有布局效果之后，在这里再带一次
  const { isKeyboardUp } = useSoftKeyboardState();
  useEffect(() => {
    const field = fieldRef.current;
    if (editing && field && field.isConnected && document.activeElement === field) bringIntoView(field);
  }, [editing, isKeyboardUp]);

  const refresh = () => {
    void queryClient.invalidateQueries({ queryKey: BOARD_QUERY_KEY });
  };

  const startEdit = () => {
    setNote('');
    setDraft(item.text);
    setEditing(true);
  };

  const cancelEdit = () => {
    setEditing(false);
    setNote('');
  };

  const withdraw = async () => {
    setNote('');
    const r = await hold.run({ pane: item.pane, op: 'withdraw', id: item.id });
    if (r === undefined) {
      setNote(`未撤回：${hold.errorMessage ?? '请求失败'}`);
      return;
    }
    refresh();
  };

  const save = async () => {
    setNote('');
    const text = draft;
    if (text.trim() === '') {
      setNote('正文不能为空；要撤回请点「撤」');
      return;
    }
    if (text === item.text) {
      cancelEdit();
      return;
    }
    if (text.length > HELD_TEXT_MAX) {
      setNote(`超过 ${HELD_TEXT_MAX} 字，未修改，也未截断`);
      return;
    }
    const r = await hold.run({ pane: item.pane, op: 'edit', id: item.id, text });
    if (r === undefined) {
      setNote(`未修改：${hold.errorMessage ?? '请求失败'}`);
      return;
    }
    setEditing(false);
    refresh();
  };

  const onKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Escape') {
      e.preventDefault();
      cancelEdit();
      return;
    }
    if (e.key === 'Enter' && !e.shiftKey && !isComposingKey(e)) {
      e.preventDefault();
      void save();
    }
  };

  return (
    <div className="held-row">
      {editing ? (
        <textarea
          className="held-row__field"
          aria-label="修改这一条"
          value={draft}
          rows={2}
          disabled={hold.isLoading}
          onChange={(e) => setDraft(e.currentTarget.value)}
          onKeyDown={onKeyDown}
          ref={(el) => {
            fieldRef.current = el;
            if (el && document.activeElement !== el) {
              el.focus();
              el.setSelectionRange(el.value.length, el.value.length);
            }
          }}
        />
      ) : (
        body
      )}
      <p className="held-row__actions">
        {editing ? (
          <>
            <button type="button" disabled={offline || hold.isLoading} onClick={() => void save()}>
              保存
            </button>
            <button type="button" onClick={cancelEdit}>
              取消
            </button>
          </>
        ) : (
          <>
            <button type="button" disabled={offline} onClick={startEdit}>
              改
            </button>
            <button type="button" disabled={offline || hold.isLoading} onClick={() => void withdraw()}>
              撤
            </button>
          </>
        )}
      </p>
      {note ? <p className="held-row__note">{note}</p> : null}
    </div>
  );
}

export default HeldRow;
