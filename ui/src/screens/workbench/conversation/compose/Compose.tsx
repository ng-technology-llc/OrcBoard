/**
 * 工作台的发送框：胶囊发送框部件（parts/compose 的 ComposeCapsule，和手机聊天页同一个，#1638）。
 * 回车发送、Shift+回车换行、组字中回车不发（可打字框部件管）；润色收在左边「＋」菜单里（开关记在本机，所有领队共用）；
 * 引用片段和「整理稿」标签在胶囊上方；粘贴图片、「＋」里添加图片；断线时只停用「发送」，输入框照样能打字。
 * 每次发送恰好一个 POST；发出的话立刻进对话时间线。不变式：没有类型断言（as const 除外）。
 */

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef } from 'react';
import type { KeyboardEvent } from 'react';
import { ComposeCapsule, bringIntoView, useKeepInView, useTidyPref } from '../../../../parts/compose';
import type { ComposeBoxHandle } from '../../../../parts/compose';
import { Text } from '../../../../parts/Text';
import { setDraft } from '../../../../api/drafts';
import { readLeadCompose, takeComposeBatch } from '../../../../api/storage';
import type { Lead } from '../../../../api/types';
import { QuoteChip } from '../quote/QuoteChip';
import { quotedBody, splitImageMarks } from '../quote/format';
import {
  clearPaneQuote,
  closeSelectionPop,
  persistPaneQuote,
  quoteOf,
  registerComposeFocus,
  usePaneQuote,
} from '../quote/store';
import { addLocalSend } from '../timeline/sendStore';
import { deliverSend } from '../timeline/retry';
import { isTouchOnly, tidyStatusLine } from './tidy';
import { useTidy } from './useTidy';
import './compose.css';

export interface ComposeProps {
  lead: NonNullable<Lead>;
  /** 断线：会失败的动作全部停用 */
  offline: boolean;
}

export function Compose({ lead, offline }: ComposeProps) {
  const pane = lead.pane;
  const boxRef = useRef<ComposeBoxHandle | null>(null);
  const quote = usePaneQuote(pane);
  const [tidyOn, setTidyOn] = useTidyPref();
  const tidy = useTidy(pane);
  const touch = useMemo(() => isTouchOnly(), []);
  const tidying = tidy.state.phase === 'pending';

  const getBox = useCallback(() => boxRef.current?.getElement() ?? null, []);
  const putBack = useCallback((value: string, caret?: number) => {
    const handle = boxRef.current;
    const el = handle?.getElement();
    if (!handle || !el) return;
    handle.setValue(value);
    el.focus();
    const at = caret ?? value.length;
    el.setSelectionRange(at, at);
  }, []);

  // 别的块（时间线的「回复」、选字引用、问领队）要把光标交给发送框
  useEffect(() => {
    registerComposeFocus(() => {
      const el = getBox();
      if (!el) return;
      el.focus();
      el.setSelectionRange(el.value.length, el.value.length);
    });
    return () => registerComposeFocus(null);
  }, [getBox]);

  // 别处（工单页、项目页的「问领队」）写进本机的草稿：挂上时读出来填进输入框、光标进去（绘制前同步写，第一帧就带着字，见下方旧版「待发送」）；
  // 存着的草稿不清：框里还有字就让存储和框里的字一致（刷新后「放回输入框」要接在这段字后面，存储空了会把它冲掉），
  // 字发出去或清空时由输入框把存储一起清；离开时输入框里还有没发的字，再存回去，下次进来还在
  useLayoutEffect(() => {
    const el = getBox();
    const handle = boxRef.current;
    if (!el || !handle) return undefined;
    const draft = readLeadCompose(pane);
    if (draft && draft.trim() !== '') {
      if (el.value !== draft) handle.setValue(draft);
      el.focus({ preventScroll: true });
      el.setSelectionRange(el.value.length, el.value.length);
      // 带着草稿进来时把框滚进视野（#1252）：矮视口里页头和卡片占去大半，框会落在视口下方；
      // 从工单页、项目页切过来时还带着上一页的滚动位置，框也可能落在视口上方。
      // 框本来就完整露着时不动（见 bringIntoView）。
      // 「露着」要算上各层滚动容器的裁剪：390 宽压到 430 高时对话栏只有 240 高，框几何上在视口里、
      // 却在栏的裁剪框外，被底部导航压着（Linux WebKit 上栏停在旧的滚动位置，#1252 的 CI 红）
      bringIntoView(el);
    }
    const keep = () => {
      if (el.value.trim() !== '') setDraft(pane, el.value);
    };
    window.addEventListener('pagehide', keep);
    return () => {
      window.removeEventListener('pagehide', keep);
      keep();
    };
  }, [pane, getBox]);

  // 屏幕键盘弹起、窗口变矮时把框带回视野（#1252，#934 剩下的一条 G5：1440 宽压到 430 高时框在视口下方 top 633.5）。
  // 只管光标在框里的那种情形：用户正在这里打字，框必须看得见；框本来就完整露着时不动（共用的做法见 parts/compose/in-view.ts）
  useKeepInView(getBox, [getBox]);

  // 旧版「待发送」列表：首次进来合并还原到输入框，并清掉旧的存储。
  // 用绘制前的 layout effect：输入框是非受控的，字在 DOM 里；放进绘制后的 effect，输入框会先以空串出现一帧以上
  // （工作台懒加载后，webkit 上读到空串，#1244 的 B-workbench-436）。顺序要排在上面的草稿还原之后，否则草稿会把合并结果冲掉
  useLayoutEffect(() => {
    const lines = takeComposeBatch(pane);
    const handle = boxRef.current;
    if (lines.length === 0 || !handle) return;
    handle.setValue([handle.getValue(), ...lines].filter((s) => s.trim() !== '').join('\n'));
  }, [pane]);

  // 整理结束（成功、失败、取消、回到原话）后光标回输入框
  const phase = tidy.state.phase;
  const prevPhase = useRef(phase);
  useEffect(() => {
    const was = prevPhase.current;
    prevPhase.current = phase;
    if (was === 'pending' && phase !== 'pending') {
      const el = getBox();
      if (el) {
        el.focus();
        el.setSelectionRange(el.value.length, el.value.length);
      }
    }
  }, [phase, getBox]);

  // 整理中输入框是停用的，Esc 到不了它：在窗口上接住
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

  const deliver = (body: string, fromBox: boolean) => {
    const q = quoteOf(pane)?.text ?? '';
    const text = q ? quotedBody(q, body) : body;
    if (q) clearPaneQuote(pane);
    tidy.reset();
    if (!fromBox) boxRef.current?.clear();
    const send = addLocalSend(pane, text);
    getBox()?.focus({ preventScroll: true });
    void deliverSend(send);
  };

  /** 回车和「发送」都走这里；返回 false 表示没发出去（输入框里的字原样留着） */
  const attempt = (raw: string, fromBox: boolean) => {
    const body = raw.trim();
    if (!body) return;
    const keep = () => {
      // 可打字框在回调返回后才清空输入框：晚一拍把原话放回去
      if (fromBox) queueMicrotask(() => {
        boxRef.current?.setValue(raw);
        persistPaneQuote(pane);
      });
    };
    if (offline || tidying) {
      keep();
      return;
    }
    const settled = tidy.state.settled !== null && tidy.state.settled.trim() === body;
    if (tidyOn && splitImageMarks(body).words && !settled) {
      keep();
      void tidy.run(raw.trim()).then((outcome) => {
        if (outcome.kind === 'text') putBack(outcome.text);
        else if (outcome.kind === 'same') deliver(body, false);
      });
      return;
    }
    deliver(body, fromBox);
  };

  const onKeyDown = (e: KeyboardEvent<HTMLDivElement>) => {
    if (e.key !== 'Escape' || e.nativeEvent.isComposing) return;
    // 「＋」菜单画在页面别处（portal），React 仍把它的按键冒泡到这里：菜单里的 Esc 只关菜单，不清引用、不回原话
    if (!(e.target instanceof Node) || !e.currentTarget.contains(e.target)) return;
    const stop = () => {
      e.preventDefault();
      e.stopPropagation();
    };
    if (tidy.state.phase === 'done') {
      const original = tidy.undo();
      if (original !== null) {
        stop();
        putBack(original);
      }
      return;
    }
    if (closeSelectionPop()) {
      stop();
      return;
    }
    const q = quoteOf(pane);
    if (q) {
      stop();
      clearPaneQuote(pane);
      const origin = q.originId
        ? document.querySelector<HTMLElement>(`[data-message-id="${CSS.escape(q.originId)}"] .message-action-btn`)
        : null;
      (origin ?? getBox())?.focus();
    }
  };

  const status = tidyStatusLine(tidy.state, touch);
  const failed = tidy.state.phase === 'error';
  const hint = touch ? '' : '回车发送，Shift+Enter 换行';

  return (
    <section className="wbc-root" data-testid="wb-compose" aria-label="发给领队" onKeyDown={onKeyDown}>
      <ComposeCapsule
        ref={boxRef}
        size="wide"
        pane={pane}
        id="wb-compose-box"
        placeholder={`发给 ${lead.name}`}
        ariaLabel={`发给 ${lead.name}`}
        inputDisabled={tidying}
        sendDisabled={offline}
        sendClassName="wbc-send"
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
        imageDisabled={offline}
        hint={hint}
        note={status ? <Text>{status}</Text> : null}
        noteFailed={failed}
        above={
          quote || tidy.state.phase === 'done' ? (
            <div className="wbc-above">
              {quote ? <QuoteChip text={quote.text} onClear={() => { clearPaneQuote(pane); getBox()?.focus(); }} /> : null}
              {tidy.state.phase === 'done' ? <span className="wbc-draft-tag">整理稿</span> : null}
            </div>
          ) : null
        }
        onSend={(text) => attempt(text, true)}
        onSendClick={() => attempt(boxRef.current?.getValue() ?? '', false)}
      />
    </section>
  );
}
