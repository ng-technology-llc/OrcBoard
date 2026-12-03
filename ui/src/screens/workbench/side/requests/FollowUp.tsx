import React, { useId, useLayoutEffect, useRef, useState } from 'react';
import { useBoard } from '../../../../api/board';
import { replyAction } from '../../../../actions/reply';
import { useAction } from '../../../../actions/useAction';
import { ComposeBox, useKeepInView, type ComposeBoxHandle } from '../../../../parts/compose';
import { followUpOf, setFollowUp } from './requests-keep';
import './requests.css';

export interface FollowUpProps {
  /** 这一项的 id：展开状态和草稿按它存（见 requests-keep.ts） */
  itemId: string;
  /** 这一项的标题：跟进的话前面带上它，领队知道说的是哪件事 */
  itemTitle: string;
  /** 领队的窗格；没有领队时不能发 */
  pane: string | null;
  offline: boolean;
}

/**
 * 「跟进」：入口写「跟进 ▸ / ▾」，点开后包含标题行、ComposeBox 多行输入框与「发送」按钮。
 * 回车或点击「发送」立即发出（发完清空），Shift+回车换行，组字中的回车不发，
 * Esc 收起并把焦点还给入口按钮。发送不留倒计时。
 */
export function FollowUp({ itemId, itemTitle, pane, offline }: FollowUpProps): React.JSX.Element {
  // 展开状态、草稿、光标和焦点放在模块里（requests-keep.ts）：整块卸掉再挂回来（窄于 1280 时）还在（#1273、#1278）。
  const key = `${pane ?? ''}|${itemId}`;
  const keyRef = useRef(key);
  keyRef.current = key;
  const [open, setOpen] = useState(() => followUpOf(key).open);
  // 同步的展开状态：收起的那一刻焦点还在框里，blur 会比重画先到，要靠它挡住「收起以后还写光标」
  const openRef = useRef(open);
  openRef.current = open;
  const [empty, setEmpty] = useState(() => followUpOf(key).draft.trim() === '');
  // 输入框不受控：字留在 DOM 里，领队状态等父级重画不会把写了一半的字清掉（#1199）。
  // 每次输入都同步进草稿，收起或卸掉输入框之后再打开时从草稿还原。
  const composeRef = useRef<ComposeBoxHandle | null>(null);
  const elRef = useRef<HTMLTextAreaElement | null>(null);
  const buttonRef = useRef<HTMLButtonElement | null>(null);
  const sendingRef = useRef(false);
  const inputId = useId();
  const { data: board } = useBoard();
  // 领队工作中时提示「发出后会排队」：按领队窗格从看板数据里找这位领队（需求面板和现状块两处共用本部件，都只传了 pane）
  const leadWorking =
    pane !== null && board?.board?.projects?.find((p) => p.lead?.pane === pane)?.lead?.status === 'working';
  const { run, isLoading, disabled, disabledReason, errorMessage } = useAction(replyAction, {
    isOffline: offline,
  });
  const cannotSend = disabled || !pane;

  // 矮屏键盘弹起、窗口变矮时光标在框里就把框带回视野（和发送框同一套做法，#1288；框展开了才有，所以跟着 open 重挂）
  useKeepInView(() => composeRef.current?.getElement() ?? null, [open]);

  // 把框的草稿、光标和焦点记进模块里。框还在页面上且还展开着才记（收起或卸掉的框不再写）
  const keepField = (el: HTMLTextAreaElement) => {
    if (!el.isConnected || !openRef.current) return;
    // 框被藏起来（窄屏收起摘要，框留在原位不卸载）时焦点是被动丢的，不是人走开的：藏着的时候不改「有没有焦点」，
    // 等框重新可见时按它还原（#1278、#1421）
    const shown = el.getClientRects().length > 0;
    setFollowUp(keyRef.current, {
      draft: el.value,
      selStart: el.selectionStart,
      selEnd: el.selectionEnd,
      focused: shown ? document.activeElement === el : followUpOf(keyRef.current).focused,
    });
  };
  const keepRef = useRef(keepField);
  keepRef.current = keepField;

  // 整块卸掉时（窄于 1280）框还在、焦点还在：卸之前记下，挂回来时还原。
  // 清理函数在框被移出 DOM 之前执行，这时还能读到光标和焦点；elRef 避免子组件句柄先被置空。
  useLayoutEffect(() => () => {
    if (elRef.current) keepRef.current(elRef.current);
  }, []);

  // 挂回来（或展开）时还原草稿、光标位置；原来有焦点的，把焦点放回去
  useLayoutEffect(() => {
    const el = composeRef.current?.getElement() ?? null;
    elRef.current = el;
    if (!open || !el) return;
    const saved = followUpOf(key);
    if (el.value !== saved.draft) {
      composeRef.current?.setValue(saved.draft);
    } else {
      setEmpty(el.value.trim() === '');
    }
    if (saved.selStart !== null) el.setSelectionRange(saved.selStart, saved.selEnd ?? saved.selStart);
    if (saved.focused && !el.disabled) el.focus();
    // 框不卸载、只是被藏起来再显示（窄屏收起摘要又回来）时没有挂回这一步：看到框重新有了大小，就把记下的焦点放回去
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(() => {
      if (el.getClientRects().length === 0 || document.activeElement === el || el.disabled) return;
      const kept = followUpOf(keyRef.current);
      if (!kept.focused) return;
      if (kept.selStart !== null) el.setSelectionRange(kept.selStart, kept.selEnd ?? kept.selStart);
      el.focus();
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, [open, key]);

  const setOpenKept = (next: boolean) => {
    openRef.current = next;
    // 收起时光标和焦点一并清掉：下次展开是干净的，不把焦点又抢回来
    setFollowUp(key, next ? { open: true } : { open: false, selStart: null, selEnd: null, focused: false });
    setOpen(next);
  };

  const sendText = async (rawText: string) => {
    const text = rawText.trim();
    if (!text) return;
    // 可打字框提交时已经把框清空了：这一下发不出去（上一句还在发），把字放回框里，不吞掉
    if (!pane || cannotSend || isLoading || sendingRef.current) {
      if (composeRef.current?.getElement()?.value === '') composeRef.current.setValue(text);
      return;
    }
    sendingRef.current = true;
    try {
      const sent = await run({ pane, text: `关于「${itemTitle}」：${text}` });
      if (sent !== undefined) {
        setFollowUp(keyRef.current, { draft: '' });
      } else if (composeRef.current?.getElement()?.value === '') {
        composeRef.current.setValue(text);
        setFollowUp(keyRef.current, { draft: text });
      }
    } finally {
      sendingRef.current = false;
    }
  };

  const track = (e: React.SyntheticEvent) => {
    if (e.target instanceof HTMLTextAreaElement) keepField(e.target);
  };

  const onKeyDown = (e: React.KeyboardEvent<HTMLDivElement>) => {
    if (e.key === 'Escape') {
      e.preventDefault();
      // 这一下 Esc 只管收起跟进框：不再传到全局的 Esc 层级（ui/Layers），否则焦点回到按钮后它会接着关掉外面那层面板（#1644）
      e.stopPropagation();
      setOpenKept(false);
      buttonRef.current?.focus();
    }
  };

  return (
    <div className="requests__followup">
      <button
        ref={buttonRef}
        type="button"
        className="requests__followup-btn"
        aria-expanded={open}
        onClick={() => setOpenKept(!open)}
      >
        {'跟进 '}
        <span className="requests__followup-arrow" aria-hidden="true">
          {open ? '▾' : '▸'}
        </span>
      </button>
      {open ? (
        <div
          className="requests__followup-box"
          onInput={track}
          onChange={track}
          onSelect={track}
          onFocus={track}
          onBlur={track}
          onKeyDown={onKeyDown}
        >
          <p className="requests__followup-label">{`发给领队（关于「${itemTitle}」）`}</p>
          <div className="requests__followup-field">
            <ComposeBox
              ref={composeRef}
              id={inputId}
              className="requests__followup-compose"
              ariaLabel={`跟进：${itemTitle}`}
              placeholder="补充一句，或催一下进度"
              multiline
              rows={2}
              disabled={cannotSend}
              showSendButton={false}
              onSend={(t) => void sendText(t)}
              onValueChange={(v) => setEmpty(v.trim() === '')}
            />
            <button
              type="button"
              className="requests__followup-send"
              disabled={cannotSend || empty || isLoading}
              onClick={() => composeRef.current?.submit()}
            >
              发送
            </button>
          </div>
          {leadWorking ? <p className="requests__followup-hint">发出后会排队，不会打断领队</p> : null}
          {disabledReason && disabled ? <p className="requests__followup-note">{disabledReason}</p> : null}
          {errorMessage ? (
            <p className="requests__followup-error" role="alert">
              {errorMessage}
            </p>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

export default FollowUp;
