import { useCallback, useEffect, useMemo, useRef } from 'react';
import type { KeyboardEvent, ReactNode, Ref } from 'react';
import { ComposeCapsule, useTidyPref, type ComposeBoxHandle } from '../../../parts/compose';
import { Text } from '../../../parts/Text';
import { QuoteChip } from '../conversation/quote/QuoteChip';
import { splitImageMarks } from '../conversation/quote/format';
import { clearPaneQuote, persistPaneQuote, usePaneQuote } from '../conversation/quote/store';
import { isTouchOnly, tidyStatusLine } from '../conversation/compose/tidy';
import { useTidy } from '../conversation/compose/useTidy';
import '../conversation/compose/compose.css';
import styles from './phone.module.css';

interface PhoneComposeProps {
  /** 草稿按窗格存（「问领队」等处写进来的草稿从这里读出）；不给就不存草稿 */
  pane?: string;
  isDisconnected: boolean;
  isTouch: boolean;
  isKeyboardUp: boolean;
  onSendMessage: (text: string) => void;
  /** 底部块的第一行（「待你回答」或「领队等你定」，#2352）：画在输入行上方、同一块里；没有就只是输入行 */
  top?: ReactNode;
  /** 底部块 DOM 引用，供父层用 ResizeObserver 量高写进 --dock-h（#2354） */
  dockRef?: Ref<HTMLElement>;
}

/**
 * 手机聊天页的发送框：胶囊发送框部件（parts/compose 的 ComposeCapsule，和宽屏同一个，#1638），浮在底部导航上方。
 * 它就是聊天页的「底部块」（#2352，data-phone-dock）：白底圆角的一块，第一行（有才画）是「待你回答」或「领队等你定」，
 * 下面是输入行（胶囊自己不再画白底和阴影）。
 * 「润色」收在左边「＋」菜单里，和宽屏共用同一个本机开关。开着润色时发送前先整理（#1639），和宽屏同一条路：
 * 向 /api/compose/tidy 要整理稿放回框里，再按发送才发出；整理中可「取消整理」或按 Esc，整理完按 Esc 回到原话；
 * 整理稿和原话一样时原话照发，发完清空输入框。
 */
export function PhoneCompose({
  pane,
  isDisconnected,
  isTouch,
  isKeyboardUp,
  onSendMessage,
  top = null,
  dockRef,
}: PhoneComposeProps) {
  const paneId = pane ?? '';
  const [tidyOn, setTidyOn] = useTidyPref();
  const tidy = useTidy(paneId);
  const touch = useMemo(() => isTouchOnly(), []);
  const tidying = tidy.state.phase === 'pending';
  const boxRef = useRef<ComposeBoxHandle | null>(null);
  // 引用片段在输入框上方（同 1440 的发送框）；发出去时由 PhoneWorkbench 接上引用
  const quote = usePaneQuote(paneId);

  const putBack = useCallback((value: string) => {
    const handle = boxRef.current;
    const el = handle?.getElement();
    if (!handle || !el) return;
    handle.setValue(value);
    el.focus();
    el.setSelectionRange(value.length, value.length);
  }, []);

  // 整理结束（成功、失败、取消、回到原话）后光标回输入框
  const phase = tidy.state.phase;
  const prevPhase = useRef(phase);
  useEffect(() => {
    const was = prevPhase.current;
    prevPhase.current = phase;
    if (was === 'pending' && phase !== 'pending') {
      const el = boxRef.current?.getElement();
      if (el) {
        el.focus();
        el.setSelectionRange(el.value.length, el.value.length);
      }
    }
  }, [phase]);

  // 整理中输入框是停用的，Esc 到不了它：在窗口上接住（非触屏的窄窗口、接了实体键盘的触屏）
  useEffect(() => {
    if (!tidying) return undefined;
    const onKey = (e: globalThis.KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      e.preventDefault();
      e.stopPropagation();
      const original = tidy.cancel();
      if (original !== null) putBack(original);
    };
    window.addEventListener('keydown', onKey, true);
    return () => window.removeEventListener('keydown', onKey, true);
  }, [tidying, tidy, putBack]);

  const deliver = (body: string) => {
    tidy.reset();
    onSendMessage(body);
  };

  /** 回车和「发送」都走这里（发送键经部件的 submit 也到这里，部件随后清框） */
  const attempt = (raw: string) => {
    const body = raw.trim();
    if (!body) return;
    const keep = () => {
      // 可打字框在回调返回后才清空输入框：晚一拍把原话放回去
      queueMicrotask(() => {
        boxRef.current?.setValue(raw);
        persistPaneQuote(paneId);
      });
    };
    if (isDisconnected || tidying) {
      keep();
      return;
    }
    const settled = tidy.state.settled !== null && tidy.state.settled.trim() === body;
    if (tidyOn && splitImageMarks(body).words && !settled) {
      keep();
      void tidy.run(body).then((outcome) => {
        if (outcome.kind === 'text') putBack(outcome.text);
        else if (outcome.kind === 'same') {
          // 整理稿和原话一样：原话照发；框里是上面 keep 放回去的原话，发完要清空，否则再点一下会重复发
          boxRef.current?.clear();
          deliver(body);
        }
      });
      return;
    }
    deliver(body);
  };

  // 整理完（框里是整理稿）按 Esc 回到原话：状态句写着「Esc 回到原话」，非触屏的窄窗口也要做到（和宽屏一样）
  const onKeyDown = (e: KeyboardEvent<HTMLElement>) => {
    if (e.key !== 'Escape' || e.nativeEvent.isComposing) return;
    // 只认输入行（胶囊部件 .cmp：胶囊、引用、状态行）里的按键：第一行和展开的答题卡也在这一块里（#2352），
    // 卡里自行填写框的 Esc 不回原话；「＋」菜单画在页面别处（portal），React 仍把它的按键冒泡到这里，菜单里的 Esc 只关菜单
    const row = e.target instanceof Element ? e.target.closest('.cmp') : null;
    if (!row || !e.currentTarget.contains(row)) return;
    if (tidy.state.phase !== 'done') return;
    const original = tidy.undo();
    if (original === null) return;
    e.preventDefault();
    e.stopPropagation();
    putBack(original);
  };

  // 屏幕键盘弹起时回车就是换行，发送只靠「发送」按钮（和 #676 的规矩一样）；接了实体键盘的触屏不算
  const enterSends = !(isTouch && isKeyboardUp);
  // 回车提示只给非触屏（输入框有焦点时才显示，部件管）
  const hint = isTouch ? '' : '回车发送，Shift+Enter 换行';
  const status = tidyStatusLine(tidy.state, touch);
  const drafted = tidy.state.phase === 'done';
  const quoteChip = quote ? (
    <QuoteChip
      text={quote.text}
      onClear={() => {
        clearPaneQuote(paneId);
        boxRef.current?.getElement()?.focus();
      }}
    />
  ) : null;

  return (
    <footer ref={dockRef} className={`lp-compose compose ${styles.compose}`} data-phone-dock="" data-glass-bar="true" onKeyDown={onKeyDown}>
      {top}
      <ComposeCapsule
        ref={boxRef}
        size="phone"
        id="lead-compose"
        pane={pane}
        placeholder="发给领队…"
        ariaLabel="发给领队"
        inputDisabled={isDisconnected || tidying}
        sendDisabled={isDisconnected}
        plusDisabled={isDisconnected}
        enterSends={enterSends}
        sendClassName="lp-send"
        busy={
          tidying
            ? {
                onCancel: () => {
                  const original = tidy.cancel();
                  if (original !== null) putBack(original);
                },
              }
            : null
        }
        tidyOn={tidyOn}
        onTidyChange={setTidyOn}
        tidyDisabled={tidying}
        hint={hint}
        note={status ? <Text>{status}</Text> : null}
        noteFailed={tidy.state.phase === 'error'}
        above={
          drafted ? (
            <div className="wbc-above">
              {quoteChip}
              <span className="wbc-draft-tag">整理稿</span>
            </div>
          ) : (
            quoteChip
          )
        }
        onSend={(text) => attempt(text)}
        onSendClick={() => boxRef.current?.submit()}
      />
    </footer>
  );
}

export default PhoneCompose;
