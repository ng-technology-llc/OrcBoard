/**
 * 答题卡展开的样子：标题、题面、领队建议、选项、出处、自行填写、不回答
 *
 * 只负责显示，动作由 AskCard 给。不变式：没有类型断言（as const 除外）。
 */

import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import type { ReactElement, Ref } from 'react';
import { Text } from '../../parts/Text';
import { Markdown } from '../../parts/messages/Markdown';
import { TimeText } from '../../parts/words/TimeText';
import { waitedSinceText } from '../../parts/words/duration';
import { clock } from '../../model/time';
import { MenuButton, MenuItem } from '../../ui/MenuButton';
import { MoreIcon } from './ask-icons';
import type { AskView } from './ask-model';
import type { HookAnswer } from './useHookAnswer';
import type { SendRecord } from './ask-send';
import { readLocal, writeLocal } from './ask-local';
import { isTouchPointer } from './ask-util';
import { WriteIn } from './WriteIn';
import type { WriteInHandle } from './WriteIn';
import { DialogQuestions } from './DialogQuestions';

export interface AskOpenCardProps {
  view: AskView;
  /** 领队窗格：整理和贴图要带 */
  pane: string;
  projectName?: string;
  /** 项目编号：项目名点进项目页；没有就只写名字 */
  projectId?: string;
  /** 画在终端页签里：「⋯」里不放「打开终端」 */
  inTerminal: boolean;
  /** 题目字号：首页、待你决定是 display（28，全屏唯一的大字）；聊天页对话里是 title（20） */
  titleSize: 'display' | 'title';
  /** 同一张卡的稳定编号（领队换了编号也认得出），出处展开和草稿按它存 */
  cardKey: string;
  /** 第几个问题；没有就不写 */
  ordinal: number | null;
  /** 一共几个问题：有就在卡底写「i / N」，没有写「第 i 个问题」 */
  total: number | null;
  /** 「查看对话 ›」的地址；没有就不写（聊天页里本来就在对话里） */
  chatHref?: string;
  reanswer: boolean;
  /** 刚点过「恢复」的那条记录：卡顶写已告诉领队 */
  restoreRec: SendRecord | null;
  inWindow: boolean;
  localError: string | null;
  /** 「打开终端」失败的原因；不影响卡的状态 */
  terminalError: string | null;
  /** 发送失败且不是被后台拒绝：写「▲ 未送达」并给重试 */
  undelivered: boolean;
  offline: boolean;
  restore: { text: string } | null;
  writeRef: Ref<WriteInHandle>;
  firstOptionRef: Ref<HTMLButtonElement>;
  writeId: string;
  onPick: (index: number) => void;
  /** 钩子题的题目与发送（useHookAnswer）；其它题的 questions 为 null */
  hook: HookAnswer;
  onSubmitText: (text: string) => void;
  onDraftChange: (text: string) => void;
  onDismiss: () => void;
  /** 打开终端：聚焦提问的领队窗格，卡和页面都不变 */
  onOpenTerminal: () => void;
  onWithdraw: () => void;
  onRetry: () => void;
  onCollapse: () => void;
}

/**
 * 上次的回答是不是点选项发出的：后台记的是 `<字母>（<名字>）`（文件题，lead_questions.option_send_text），
 * 也可能是 `<字母>`、`选 <字母>`、`选 <字母>：<名字>`（后面可接「。补充：…」），或某个选项自己的 reply；其余都按手写的话算。
 */
function lastWasPick(previous: string, options: AskView['options']): boolean {
  const text = previous.trim();
  if (/^选(项)?\s*\S{1,3}[：:\s]|^选项\s*\S/.test(text)) return true;
  return options.some((opt) => {
    const key = opt.key;
    const same = [opt.reply, opt.label, key, key && `选 ${key}`, key && `${key}（${opt.label}）`, key && `${key}(${opt.label})`];
    return same.some((c) => typeof c === 'string' && c !== '' && (text === c || text.startsWith(`${c}。补充：`)));
  });
}

function reaskedLine(view: AskView): string | null {
  if (!view.reasked || view.previousAnswer === null) return null;
  const when = view.previousAnsweredAt ? `（${clock(view.previousAnsweredAt)}）` : '';
  if (view.reaskedReason === 'lead_spoke') {
    return `你上次的回复：${view.previousAnswer}${when}；领队之后有新消息，这个问题仍未关闭`;
  }
  // 上次是自己写的话（不是点选项发出的），领队改写就是在回应这句追问，卡上要说清
  const followUp = lastWasPick(view.previousAnswer, view.options) ? '' : '，已按你的追问改写';
  return `你上次的回答：${view.previousAnswer}${when}；领队随后更新了这个问题${followUp}`;
}

/** 找到负责下移的宿主元素（待你决定页为 .ib-focus），找不到就回落到卡本身 */
function dropHostOf(card: HTMLElement): HTMLElement {
  const found = card.closest('[data-kb-drop-host]');
  return found instanceof HTMLElement ? found : card;
}

/**
 * 软键盘弹起时，正在输入的这张卡要整块落在键盘上方：卡底超出可见区就把所在的滚动区往上滚。
 * 键盘信号来自 visualViewport（外壳里那一个 useSoftKeyboard 同一个来源），收起时不动（外壳放回原位）。
 * resize 和 scroll 都要接：Safari 弹键盘时先 resize、再平移可视区域（只派发 scroll）。
 */
function keepAboveKeyboard(card: HTMLElement, host: HTMLElement): void {
  // 先放回原位再量：上一次为贴住附件栏往下挪的量（写在宿主上的 --kb-drop）不算进卡的位置
  host.style.removeProperty('--kb-drop');
  const vv = window.visualViewport;
  if (!vv || vv.height >= window.innerHeight - 100) return;
  if (!card.contains(document.activeElement)) return;
  const acc = Reflect.get(window, '__kbAccessory');
  // 可视区域的底边按布局坐标算：真机 Safari 会把可视区域往下平移（offsetTop 变大，#1352），卡的位置是布局坐标，要一起加上
  const limit = vv.offsetTop + vv.height - (typeof acc === 'number' ? acc : 0);
  const over = card.getBoundingClientRect().bottom - limit;
  // 压进键盘的往上滚；离键盘太远的（可视区域平移以后，原先对好的位置会空出一截）往回滚，空白不超过 24（设计 lead-desk.md「屏幕键盘」）
  if (over <= 0 && over >= -24) return;
  const main = document.getElementById('main-content');
  if (main && main.scrollHeight > main.clientHeight) main.scrollTop += over;
  else window.scrollBy(0, over);
  // 往回滚不动（卡排在滚动区最上面，滚动位置已经是 0，#1704）：剩下的空白写进宿主上的 --kb-drop，由页面让整块焦点区往下挪（待你决定页，见 inbox.css）
  const gap = limit - card.getBoundingClientRect().bottom;
  if (gap > 24) host.style.setProperty('--kb-drop', `${Math.floor(gap)}px`);
}

/** 元素往上最近一个真能纵向滚的祖先；找不到就是整页 */
function scrollerOf(el: HTMLElement): HTMLElement | null {
  for (let node = el.parentElement; node; node = node.parentElement) {
    const overflowY = getComputedStyle(node).overflowY;
    if ((overflowY === 'auto' || overflowY === 'scroll') && node.scrollHeight > node.clientHeight) return node;
  }
  return null;
}

/**
 * 在自行填写框里点进去时，题目和框要一起看得见（#1637）：28 的题目占得高，矮屏上浏览器把框滚到正中，题目常被推出视野。
 * 软键盘弹着（可视区比窗口矮一截）时不管，交给 keepAboveKeyboard；题目已经看得见、或者题目到框底放不进可见区时都不动；否则只往回滚到题目刚好露出，框仍在可见区里、没被别的层盖住。
 */
function keepHeadingWithField(card: HTMLElement, field: HTMLElement): void {
  const vv = window.visualViewport;
  // 软键盘弹着时由 keepAboveKeyboard 管：整张卡落在键盘上方优先
  if (vv && vv.height < window.innerHeight - 100) return;
  const heading = card.querySelector('.ask-heading') ?? card;
  const scroller = scrollerOf(card);
  const cs = scroller ? getComputedStyle(scroller) : null;
  const viewBottom = vv ? vv.offsetTop + vv.height : window.innerHeight;
  const box = scroller ? scroller.getBoundingClientRect() : { top: 0, bottom: viewBottom };
  const top = Math.max(box.top + (cs ? Number.parseFloat(cs.scrollPaddingTop) || 0 : 0), 0);
  const bottom = Math.min(box.bottom - (cs ? Number.parseFloat(cs.scrollPaddingBottom) || 0 : 0), viewBottom);
  const h = heading.getBoundingClientRect();
  const f = field.getBoundingClientRect();
  if (h.top >= top) return;
  if (f.bottom - h.top > bottom - top) return;
  const delta = h.top - top;
  const move = (by: number): void => {
    if (scroller) scroller.scrollTop += by;
    else window.scrollBy(0, by);
  };
  move(delta);
  // 可见区底部可能还盖着别的层（聊天页的发送区、提醒条）：滚完框的中心点不落在框上就退回去，框要紧
  const after = field.getBoundingClientRect();
  const hit = document.elementFromPoint(after.left + after.width / 2, after.top + after.height / 2);
  if (!hit || !field.contains(hit)) move(-delta);
}

/** 卡头右边「已等待 N」：半分钟重写一次，够跟上分钟数 */
function WaitedText({ since }: { since: string }): ReactElement | null {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 30000);
    return () => clearInterval(timer);
  }, []);
  const waited = waitedSinceText(since, now);
  return waited ? <span className="ask-head__time">已等待 {waited}</span> : null;
}

/**
 * 题面正文只露 4 行（样式里按行高算的最大高度）；露不全时下面给「展开全文」，点了全文出来，再点收起。
 * 是否露不全按实际排出来的高度量：窗口变宽变窄、Markdown 晚到都会重量一次。
 */
function ClampedBody({ text }: { text: string }): ReactElement {
  const boxRef = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false);
  const [over, setOver] = useState(false);
  useLayoutEffect(() => {
    const box = boxRef.current;
    if (!box || open) return;
    const measure = (): void => setOver(box.scrollHeight > box.clientHeight + 1);
    measure();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(measure);
    observer.observe(box);
    const inner = box.firstElementChild;
    if (inner) observer.observe(inner);
    return () => observer.disconnect();
  }, [open, text]);
  return (
    <>
      <div ref={boxRef} className="ask-body-box" data-clamped={open ? 'no' : 'yes'}>
        <Markdown text={text} className="ask-body" />
      </div>
      {over || open ? (
        <button type="button" className="ask-btn ask-btn--link ask-body__more" aria-expanded={open} onClick={() => setOpen(!open)}>
          {open ? '收起全文' : '展开全文'}
        </button>
      ) : null}
    </>
  );
}

export function AskOpenCard(props: AskOpenCardProps): ReactElement {
  const { view, projectName, projectId, cardKey, ordinal, reanswer, restoreRec, inWindow, localError, terminalError, offline } = props;
  const cardRef = useRef<HTMLElement>(null);
  useEffect(() => {
    const vv = window.visualViewport;
    const card = cardRef.current;
    if (!vv || !card) return;
    const host = dropHostOf(card);
    const onResize = (): void => keepAboveKeyboard(card, host);
    vv.addEventListener('resize', onResize);
    vv.addEventListener('scroll', onResize);
    return () => {
      vv.removeEventListener('resize', onResize);
      vv.removeEventListener('scroll', onResize);
      host.style.removeProperty('--kb-drop');
    };
  }, []);
  // 点进自行填写框：浏览器先把框滚进视野（在 focus 事件之后），下一帧再看题目要不要一起带进来
  useEffect(() => {
    const card = cardRef.current;
    if (!card) return;
    let frame = 0;
    const onFocusIn = (event: FocusEvent): void => {
      const target = event.target;
      if (!(target instanceof HTMLTextAreaElement) || !target.closest('.ask-write')) return;
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => {
        frame = requestAnimationFrame(() => keepHeadingWithField(card, target));
      });
    };
    card.addEventListener('focusin', onFocusIn);
    return () => {
      cancelAnimationFrame(frame);
      card.removeEventListener('focusin', onFocusIn);
    };
  }, []);
  const dialogCard = view.kind === 'dialog';
  // 钩子题：每道题的题面、选项、自己写都在 DialogQuestions 里，卡上不再写总题目和选项
  const hookQuestions = props.hook.questions;
  const touchPointer = isTouchPointer();
  const optionIdBase = useId();
  const restoreNote = restoreRec
    ? view.advice
      ? '已告诉领队：这题你要自己回答'
      : '已告诉领队：这题你先别定，等我的回答'
    : null;
  const lineReasked = reaskedLine(view);
  // 出处：刷新或领队重新列题以后仍是展开的
  const [sourceOpen, setSourceOpen] = useState<boolean>(() => readLocal('source', cardKey) === '1');
  // 没发出去的草稿：刷新或重新列题以后放回自行填写框
  const [draft] = useState<{ text: string } | null>(() => {
    const text = readLocal('draft', cardKey);
    return text ? { text } : null;
  });
  // 文件题的「自行填写」：平时只是选项最后一行，点一下原地换成框并聚焦；已有草稿或整理稿就直接展开（不抢焦点）
  const [writeOpen, setWriteOpen] = useState<boolean>(() => !view.choiceRows || props.restore !== null || draft !== null);
  const [focusWriteOnOpen, setFocusWriteOnOpen] = useState(false);
  useEffect(() => {
    if (props.restore !== null) {
      setFocusWriteOnOpen(false);
      setWriteOpen(true);
    }
  }, [props.restore]);
  // 出处：领队第一次问的原文；没有原文就写题号和提出的时刻
  const meta = [view.number ? `问题 ${view.number}` : null, view.fromAt ? `${clock(view.fromAt)} 提出` : null]
    .filter((part): part is string => part !== null)
    .join('，');
  const sourceText = view.source ?? (meta !== '' ? meta : null);
  // 任务卡的说明写在卡上；其它题的说明跟在出处里
  const sourceExtra = !view.isTask && view.explanation ? view.explanation : null;
  // 有选项的题才有出处和「打开终端」；只打字回答的题卡上只有输入框
  const choiceCard = view.options.length > 0;
  const hasSource = hookQuestions === null && (choiceCard || view.source !== null || sourceExtra !== null);

  const toggleSource = (): void => {
    const next = !sourceOpen;
    setSourceOpen(next);
    writeLocal('source', cardKey, next ? '1' : null);
  };

  // 「⋯」菜单里的两项：原文（有出处的题）、打开终端（触屏和终端页签里不放，设计 2.3、#1547）
  const showTerminalItem = !touchPointer && !props.inTerminal;
  const hasMore = hasSource || showTerminalItem;
  const position = ordinal === null ? null : props.total !== null ? `${ordinal} / ${props.total}` : `第 ${ordinal} 个问题`;

  return (
    <article
      ref={cardRef}
      className={`ask-card ask-card--${props.titleSize}${offline ? ' ask-card--offline' : ''}`}
      data-state="open"
      data-kind={view.kind}
    >
      {restoreNote && restoreRec ? (
        <p className="ask-restore">
          <span className="ask-restore__said">{restoreNote}</span>
          <span className="ask-row__state">{inWindow ? '✻ 发送中' : '✓ 已送达'}</span>
          <TimeText at={restoreRec.at} className="ask-row__time" />
          {inWindow ? (
            <button type="button" className="ask-btn ask-btn--link" onClick={props.onWithdraw}>撤回</button>
          ) : null}
        </p>
      ) : null}
      <header className="ask-head">
        <span className="ask-head__word">{reanswer ? '重新回答' : '待你回答'}</span>
        {view.header ? <span className="ask-head__tag">{view.header}</span> : null}
        {view.fromAt ? <WaitedText since={view.fromAt} /> : null}
      </header>
      {hookQuestions === null || projectName ? (
        <div className="ask-heading">
          {hookQuestions === null ? <Text as="h3" className="ask-title">{view.title}</Text> : null}
          {projectName && projectId ? (
            <a className="ask-head__project" href={`#${encodeURIComponent(projectId)}`}>{projectName}</a>
          ) : projectName ? (
            <Text className="ask-head__project">{projectName}</Text>
          ) : null}
        </div>
      ) : null}
      {lineReasked ? <Text as="p" className="ask-note">{lineReasked}</Text> : null}
      {view.body ? <ClampedBody text={view.body} /> : null}
      {view.isTask && view.explanation ? <Markdown text={view.explanation} className="ask-explain" /> : null}
      {view.pro ? (
        <p className="ask-pro"><span className="ask-pro__label">好处</span><Text>{view.pro}</Text></p>
      ) : null}
      {view.con ? (
        <p className="ask-con"><span className="ask-con__label">坏处</span><Text>{view.con}</Text></p>
      ) : null}
      {view.fallbackLast ? <Text as="p" className="ask-fallback">{view.fallbackLast}</Text> : null}
      {view.advice !== null ? (
        <p className="ask-advice">
          <span className="ask-advice__label">领队建议</span>
          <Text className="ask-advice__text">{view.advice}</Text>
        </p>
      ) : null}
      {hookQuestions !== null ? (
        <DialogQuestions questions={hookQuestions} disabled={offline} onSubmit={props.hook.submit} />
      ) : null}
      {view.options.length > 0 && hookQuestions === null ? (
        <div className="ask-options">
          {view.options.map((opt, index) => {
            const recommended = index === view.recommendedIndex;
            return (
              <button
                key={`${index}-${opt.label}`}
                ref={index === 0 ? props.firstOptionRef : undefined}
                type="button"
                className={recommended ? 'ask-opt ask-opt--rec' : 'ask-opt'}
                // 按钮名只取选项字母（#1172 的 B-workbench-104 照旧找名为「A」的按钮），名字和说明当描述读；文件题的编号行同样只取字母
                aria-label={opt.key ?? (opt.description ? opt.label : undefined)}
                aria-describedby={opt.description ? `${optionIdBase}-opt-${index}` : undefined}
                disabled={offline}
                onClick={() => props.onPick(index)}
              >
                {opt.key ? <span className="ask-opt__num" aria-hidden="true">{opt.key}</span> : null}
                <Text className="ask-opt__label">{opt.label}</Text>
                {opt.description ? <span id={`${optionIdBase}-opt-${index}`} className="ask-opt__desc"><Text>{opt.description}</Text></span> : null}
                {recommended ? (
                  <span className="ask-opt__tag" aria-hidden="true">推荐</span>
                ) : null}
              </button>
            );
          })}
          {view.choiceRows && view.allowWrite && !dialogCard && !writeOpen ? (
            <button
              type="button"
              className="ask-opt ask-opt--write"
              aria-expanded={false}
              disabled={offline}
              onClick={() => {
                setFocusWriteOnOpen(true);
                setWriteOpen(true);
              }}
            >
              <Text className="ask-opt__label">自行填写</Text>
            </button>
          ) : null}
        </div>
      ) : null}
      {!dialogCard && view.allowWrite && (!view.choiceRows || writeOpen) ? (
        <WriteIn
          ref={props.writeRef}
          pane={props.pane}
          id={props.writeId}
          disabled={offline}
          autoFocus={focusWriteOnOpen}
          restore={props.restore ?? draft}
          onDraftChange={props.onDraftChange}
          onSubmit={props.onSubmitText}
        />
      ) : null}
      {terminalError ? (
        <p className="ask-error" role="status">
          <Text>{`无法切换终端：${terminalError}`}</Text>
        </p>
      ) : null}
      {localError && props.undelivered ? (
        <div className="ask-fail">
          <p className="ask-error" role="alert">
            <span className="ask-mark">▲ 未送达</span>{' '}
            <Text>{localError}</Text>
          </p>
          <button type="button" className="ask-btn" disabled={offline} onClick={props.onRetry}>
            重试
          </button>
        </div>
      ) : localError ? (
        <p className="ask-error" role="alert">
          <Text>{localError}</Text>
        </p>
      ) : null}
      {sourceOpen && hasSource ? (
        <div className="ask-source" data-testid="ask-source">
          {sourceText !== null ? <Markdown text={sourceText} className="ask-source__text" /> : null}
          {sourceExtra !== null ? <Markdown text={sourceExtra} className="ask-source__extra" /> : null}
        </div>
      ) : null}
      {/* 卡底一行：左「i / N」和露在卡上的次要动作，右「查看对话 ›」和「⋯」（原文、打开终端） */}
      <footer className="ask-foot">
        {position !== null ? <span className="ask-foot__pos">{position}</span> : null}
        {hookQuestions !== null ? (
          <>
            <button type="button" className="ask-btn ask-btn--link" onClick={() => props.hook.decline('chat')} disabled={offline}>
              聊聊这个
            </button>
            <button type="button" className="ask-btn ask-btn--link" onClick={() => props.hook.decline('skip')} disabled={offline}>
              跳过（领队定）
            </button>
          </>
        ) : !dialogCard && !reanswer ? (
          <button type="button" className="ask-btn ask-btn--link" onClick={props.onDismiss} disabled={offline}>
            跳过（领队定）
          </button>
        ) : null}
        {reanswer ? (
          <button type="button" className="ask-btn ask-btn--link" onClick={props.onCollapse}>
            收起
          </button>
        ) : null}
        {props.chatHref || hasMore ? (
          <span className="ask-foot__end">
            {props.chatHref ? (
              <a className="ask-foot__chat" href={props.chatHref}>查看对话 ›</a>
            ) : null}
            {hasMore ? (
              <MenuButton aria-label="更多操作" icon={<MoreIcon />} variant="plain" align="end" data-testid="ask-more">
                {hasSource ? <MenuItem onSelect={toggleSource}>{sourceOpen ? '收起原文' : '原文'}</MenuItem> : null}
                {showTerminalItem ? (
                  <MenuItem onSelect={props.onOpenTerminal}><span data-pane={props.pane}>打开终端</span></MenuItem>
                ) : null}
              </MenuButton>
            ) : null}
          </span>
        ) : null}
      </footer>
      {offline ? <p className="ask-offline">无法连接看板服务，暂不能发送</p> : null}
    </article>
  );
}

export default AskOpenCard;
