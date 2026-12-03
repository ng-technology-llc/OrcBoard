import React, { useEffect, useRef, useState } from 'react';
import { Text } from '../../../../parts/Text';
import { clock } from '../../../../model/time';
import { HELD_TEXT_MAX, joinQuote, splitQuote, statusViewOf, type HeldAction, type HeldItem } from './view';

/** 组字中的回车是选字，不保存 */
function isComposingKey(e: React.KeyboardEvent<HTMLTextAreaElement>): boolean {
  return e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229;
}

/** 屏幕键盘弹起（可视区域被占掉一截）时回车是换行，保存只靠「保存」按钮；接了实体键盘的平板可视区域不变矮，回车仍保存 */
function enterSaves(): boolean {
  if (typeof window === 'undefined') return true;
  const vv = window.visualViewport;
  return !vv || vv.height >= window.innerHeight - 100;
}

/** 把整条编辑滚进可视区（没有 scrollIntoView 的环境，如 jsdom，不滚） */
function keepBlockInView(el: HTMLElement): void {
  if (typeof el.scrollIntoView === 'function') el.scrollIntoView({ block: 'nearest' });
}

const ACTION_LABEL: Record<HeldAction, string> = {
  edit: '编辑',
  withdraw: '撤回',
  undo: '撤回',
  retry: '再发一次',
  confirm: '领队收到了',
  abandon: '不发了',
  putback: '放回输入框',
};

export interface HeldItemViewProps {
  item: HeldItem;
  /** 要显示的正文（含本页刚保存、看板还没追上的改动） */
  text: string;
  offline: boolean;
  busy: boolean;
  offlineReason: string;
  onAction: (action: HeldAction, item: HeldItem) => void;
  /** 保存编辑：拿到最终正文（含是否保留引用的结果）；返回 false 表示没改成，留在编辑里 */
  onSave: (item: HeldItem, text: string) => Promise<boolean>;
}

/** 一条发件箱消息：自己这一侧的气泡，下面一行状态和动作；待送达的可在原位编辑 */
export function HeldItemView(props: HeldItemViewProps): React.JSX.Element {
  const { item, text, offline, busy, offlineReason, onAction, onSave } = props;
  const view = statusViewOf(item);
  const parts = splitQuote(text);

  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState('');
  const [keepQuote, setKeepQuote] = useState(true);
  const [saving, setSaving] = useState(false);
  const areaRef = useRef<HTMLTextAreaElement | null>(null);
  const editBlockRef = useRef<HTMLDivElement | null>(null);
  const editBtnRef = useRef<HTMLButtonElement | null>(null);
  const wasEditing = useRef(false);

  // 屏幕键盘弹起（视口变矮）时，编辑的焦点还在这一条里，就把整条编辑（框、保存、取消）滚进可视区
  useEffect(() => {
    if (!editing) return undefined;
    const keepInView = () => {
      const el = editBlockRef.current;
      if (el && el.contains(document.activeElement)) keepBlockInView(el);
    };
    window.addEventListener('resize', keepInView);
    window.visualViewport?.addEventListener('resize', keepInView);
    return () => {
      window.removeEventListener('resize', keepInView);
      window.visualViewport?.removeEventListener('resize', keepInView);
    };
  }, [editing]);

  useEffect(() => {
    const area = areaRef.current;
    if (editing && area) {
      area.focus();
      area.setSelectionRange(area.value.length, area.value.length);
    }
    if (!editing && wasEditing.current) editBtnRef.current?.focus();
    wasEditing.current = editing;
  }, [editing]);

  const startEdit = () => {
    setDraft(parts.words);
    setKeepQuote(true);
    setEditing(true);
  };
  const cancel = () => setEditing(false);
  const save = async () => {
    if (saving) return;
    setSaving(true);
    const quote = keepQuote ? parts.quote : '';
    const ok = await onSave(item, joinQuote(quote, draft.trim()));
    setSaving(false);
    if (ok) setEditing(false);
  };

  const onKeyDown = (e: React.KeyboardEvent<HTMLTextAreaElement>) => {
    if (e.key === 'Escape') {
      e.preventDefault();
      e.stopPropagation();
      cancel();
      return;
    }
    if (e.key === 'Enter' && !e.shiftKey && !isComposingKey(e) && enterSaves()) {
      e.preventDefault();
      void save();
    }
  };

  const at = item.created_at ? clock(item.created_at) : '';
  const disabled = offline || busy;
  const title = offline ? offlineReason : undefined;

  const actionButton = (action: HeldAction) => {
    const label = action === 'retry' && item.status === 'undelivered' ? '重试' : ACTION_LABEL[action];
    // 未送达上的「重试」就是「再发一次」，读屏读两个名字
    const aria = action === 'retry' && item.status === 'undelivered' ? '重试（再发一次）' : undefined;
    return (
      <button
        key={action}
        ref={action === 'edit' ? editBtnRef : undefined}
        type="button"
        className="held__act"
        data-held-action={action}
        aria-label={aria}
        disabled={disabled}
        title={title}
        onClick={() => (action === 'edit' ? startEdit() : onAction(action, item))}
      >
        {label}
      </button>
    );
  };

  return (
    <li
      className={`held__item is-owner is-${view.tone}`}
      data-held-item=""
      data-held-id={item.id}
      data-outbox-id={item.id}
      data-held-status={item.status}
    >
      {editing ? (
        <div
          ref={editBlockRef}
          className="held__edit"
          onFocus={(e) => keepBlockInView(e.currentTarget)}
        >
          {parts.quote !== '' && keepQuote ? (
            <div className="held__quote" data-held-quote="">
              <span className="held__quote-text">
                <Text>{parts.quote}</Text>
              </span>
              <button
                type="button"
                className="held__quote-clear"
                title="去掉引用"
                onClick={() => setKeepQuote(false)}
              >
                ×
              </button>
            </div>
          ) : null}
          <textarea
            ref={areaRef}
            className="held__input"
            rows={2}
            aria-label="修改这一条"
            value={draft}
            maxLength={HELD_TEXT_MAX}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={onKeyDown}
          />
          <div className="held__receipt">
            <button type="button" className="held__act" disabled={disabled || saving} title={title} onClick={() => void save()}>
              保存
            </button>
            <button type="button" className="held__act" onClick={cancel}>
              取消
            </button>
          </div>
        </div>
      ) : (
        <>
          {parts.quote !== '' ? (
            <div className="held__quote" data-held-quote="">
              <span className="held__quote-text">
                <Text>{parts.quote}</Text>
              </span>
            </div>
          ) : null}
          <p className="held__text">
            <Text>{parts.words}</Text>
          </p>
          {view.tail.length > 0 ? (
            <pre className="held__tail" aria-label="终端最后几行">
              {view.tail.join('\n')}
            </pre>
          ) : null}
          <div className="held__receipt">
            <span className="held__status">
              <span aria-hidden="true">{view.mark}</span> {view.word}
              {view.hint ? ` · ${view.hint}` : ''}
            </span>
            {at ? <time className="held__time" dateTime={item.created_at}>{at}</time> : null}
            {view.actions.map((a) => actionButton(a))}
          </div>
        </>
      )}
    </li>
  );
}

export default HeldItemView;
