/**
 * 「工人和需求」面板（#1642，方案 #1621 第 2.2 节）：聊天页右栏和手机三个页签里的东西收进一个面板，
 * 分「需求 / 工人 / 领队」三段（段名带数）。宽屏和手机用同一份内容：窄于 1024 从底部升起，
 * 1024–1279 盖在内容上，≥1280 和内容并排（面板部件 ui/Sheet，分段 ui/Segmented）。
 * 并排时用不引对话框库的 ui/SideSheet，盖在内容上时第一次要开才下载 ui/Sheet：
 * 宽屏进页面就并排开着面板，不能把 Radix Dialog（连带菜单那一块）带进工作台首屏（#1643，首屏字节预算）。
 * 「领队」段（领队简报、模型、设置、终端实况）同样切到那一段才下载，面板默认在「需求」段。
 *
 * 本单只做部件和演示页（parts.html#lead-panel），挂进聊天页是后面两张单的事（宽屏、手机各一张）。
 * 面板开关、当前是哪一段由调用方定（受控）；不给 segment 时面板自己记。
 *
 * 跟页面上别的东西打交道只有两处，都走页面本身：
 * - 「转给领队」：把话填进当前页面上的那个发送框（手机、宽屏都认，找法同 side/status/AnomaliesSection）；
 * - 点一道待答题：回到提醒条那张卡（工作台根给的卡片通道 card-focus，不在工作台里时只把焦点放到提醒条）。
 * 面板盖在内容上时（模态），这两件事做完先收起面板，发送框、提醒条才露得出来、拿得到焦点。
 *
 * 不变式：除 as const 外没有类型断言。画面不引用别的画面。
 */

import { useCallback, useEffect, useId, useRef, useState, type JSX } from 'react';
import { useBoard } from '../../../api/board';
import type { Project } from '../../../api/types';
import { sheetPlacement } from '../../../ui/sheet-placement';
import { SideSheet } from '../../../ui/SideSheet';
import { Segmented } from '../../../ui/Segmented';
import { useWidth } from '../../../ui/useWidth';
import { readAsk } from '../../../cards/ask/ask-model';
import { useWorkbenchCards } from '../card-focus';
import { lazyPart } from '../lazy-part';
import { RequestsSegment } from './RequestsSegment';
import type { WorkersSegmentProps } from './WorkersSegment';
import { PANEL_SEGMENTS, segmentLabels, type PanelSegment } from './model';
import '../side/status/status.css';
import './panel.css';

export const LEAD_PANEL_TITLE = '工人和需求';

/** 「工人」段：面板默认停在「需求」段，切到「工人」才从 extras 按需下载（#2558）；下载期间挂外壳的「画面还在加载」标志 */
const WorkersSegment = lazyPart<WorkersSegmentProps>(
  () => import('../extras').then((m) => ({ default: m.WorkersSegment })),
  { placeholder: <div data-screen-loading="" hidden /> },
);

/** 「领队」段：切到这一段才下载；下载期间挂外壳的「画面还在加载」标志 */
const LazyLeadSegment = lazyPart(() => import('./LeadSegment'), {
  placeholder: <div data-screen-loading="" hidden />,
});

/** 盖在内容上的面板（带着 Radix Dialog）：并排时不下载；下载期间挂外壳的「画面还在加载」标志 */
const LazySheet = lazyPart(() => import('../../../ui/Sheet'), {
  placeholder: <div data-screen-loading="" hidden />,
});

/** 面板会盖在内容上的宽度（窄于 1280）先把 Sheet 下好：点开时同步画出来，不隔一次下载 */
export function preloadCoveringPanel(): void {
  LazySheet.preload();
}

export interface LeadPanelProps {
  /** 工作区（项目 id 或名字）；找不到时取看板第一个项目，和右栏同一个找法 */
  ws: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  /** 当前段；不给就由面板自己记，从「需求」开始 */
  segment?: PanelSegment;
  onSegmentChange?: (segment: PanelSegment) => void;
  /** ≥1280 时和内容并排（默认）；false 就一律盖在内容上 */
  side?: boolean;
}

/** 页面上的发送框：和异常块「转给领队」认的是同几个框、同样的先后（手机 #lead-compose，宽屏 #wb-compose-box） */
function composeBox(): HTMLElement | null {
  return document.getElementById('lead-compose') ?? document.getElementById('wb-compose-box');
}

type LeadAsk = NonNullable<NonNullable<NonNullable<Project['lead']>['report']>['asks']>[number]; // copy-ok: 接口字段名

function pickProject(projects: readonly Project[] | undefined, ws: string): Project | undefined {
  if (!projects || projects.length === 0) return undefined;
  return projects.find((p) => p.id === ws || p.name === ws) ?? projects[0];
}

/** 下一拍再放焦点：面板收起时会把焦点还给打开它的按钮，要排在那之后 */
function focusLater(find: () => HTMLElement | null): void {
  setTimeout(() => find()?.focus(), 0);
}

/** 要找的东西一直没画出来时最多等这么久 */
const WAIT_PRESENT_MS = 10_000;

/**
 * 下一拍（同 focusLater 的理由）找对话里那张卡：一出现就滚到眼前，焦点等 findFocus(卡) 找得到再放（#1818）。
 * 两种情况要等：卡还没画出来（刚进页面时看板先到、对话记录后到，面板里那一行已经能点，对话里的卡还没有）；
 * 卡画出来了但还不是要的样子（刚答完的题在撤回窗口里是「发送中 · 撤回」那一行，窗口过了才换成带「重新回答」的已答卡，
 * 换的时候整行重画，先放上去的焦点会掉到页面上）。重画出来的是新的一行，再滚一次。
 * 返回取消：又点了别的、面板卸下时调；用户自己点、按键、滚轮，或等满 WAIT_PRESENT_MS 也不再等。不论怎么结束都调一次 onEnd。
 */
function revealWhenReady(
  findRow: () => HTMLElement | null,
  findFocus: (row: HTMLElement) => HTMLElement | null,
  onEnd: () => void,
  scrollBlock: ScrollLogicalPosition = 'center',
): () => void {
  const stop = new AbortController();
  let observer: MutationObserver | null = null;
  const timers: ReturnType<typeof setTimeout>[] = [];
  let ended = false;
  let scrolled: HTMLElement | null = null;
  const cancel = (): void => {
    if (ended) return;
    ended = true;
    for (const t of timers) clearTimeout(t);
    observer?.disconnect();
    stop.abort();
    onEnd();
  };
  const tryNow = (): boolean => {
    const row = findRow();
    if (!row) return false;
    if (row !== scrolled) {
      scrolled = row;
      row.scrollIntoView?.({ block: scrollBlock });
    }
    const target = findFocus(row);
    if (!target) return false;
    cancel();
    target.focus({ preventScroll: true });
    return true;
  };
  timers.push(
    setTimeout(() => {
      if (tryNow()) return;
      observer = new MutationObserver(() => void tryNow());
      // 卡换样子时可能只改 data-state 不重画整行：这个属性的变化也要再找一次
      observer.observe(document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ['data-state'] });
      for (const type of ['pointerdown', 'keydown', 'wheel'] as const) {
        window.addEventListener(type, cancel, { capture: true, passive: true, signal: stop.signal });
      }
    }, 0),
    setTimeout(cancel, WAIT_PRESENT_MS),
  );
  return cancel;
}

export function LeadPanel({ ws, open, onOpenChange, segment: segmentProp, onSegmentChange, side = true }: LeadPanelProps): JSX.Element {
  const { data: board, isDisconnected } = useBoard();
  const project = pickProject(board?.board?.projects, ws);
  const { width } = useWidth();
  const covering = sheetPlacement(width, side) !== 'side';
  // 盖在内容上时，第一次要开以后才挂 LazySheet（挂上就开始下载对话框库）；之后一直挂着，关上照 Sheet 自己的走
  const [modalWanted, setModalWanted] = useState(open && covering);
  useEffect(() => {
    if (covering) preloadCoveringPanel();
    if (open && covering) setModalWanted(true);
  }, [open, covering]);
  const cards = useWorkbenchCards();
  const panelId = useId();

  const [ownSegment, setOwnSegment] = useState<PanelSegment>('requests');
  const segment = segmentProp ?? ownSegment;
  const setSegment = useCallback(
    (next: PanelSegment) => {
      setOwnSegment(next);
      onSegmentChange?.(next);
    },
    [onSegmentChange],
  );

  const labels = segmentLabels(project);
  const options = PANEL_SEGMENTS.map((value) => ({ value, label: labels[value] }));

  // 面板盖在内容上时先收起，后面的发送框、提醒条才拿得到焦点
  const yieldToPage = useCallback(
    (find: () => HTMLElement | null) => {
      if (covering) {
        onOpenChange(false);
        focusLater(find);
      }
    },
    [covering, onOpenChange],
  );

  const onFilled = useCallback(() => {
    if (covering) yieldToPage(composeBox);
    else focusLater(composeBox);
  }, [covering, yieldToPage]);

  // 点已答题时还在等对话里那张卡的那一次（存它的取消）；再点一道或面板卸下就不等了，等完、不等了都清掉
  const pendingReveal = useRef<(() => void) | null>(null);
  useEffect(() => () => pendingReveal.current?.(), []);

  const onPickAsk = useCallback(
    (ask: LeadAsk) => {
      const question = String(ask.question ?? '').trim();
      pendingReveal.current?.();
      pendingReveal.current = null;
      // 已答待确认的题不在提醒条里（#1770）：它的卡在对话里（时间线那份卡），滚到眼前，焦点放在「重新回答」上（#1818）
      if (ask.answered === true || ask.awaiting_confirm === true) {
        const answered = cards.data.timelineCards.find((c) => c.kind === 'ask' && c.title.trim() === question);
        // 对话里那张卡收成一行，行首是卡头标题（和卡本体同一个读法 readAsk）
        const title = answered ? readAsk(answered.ask)?.title : undefined;
        // 面板盖在内容上时先收起，卡才露得出来
        if (covering) onOpenChange(false);
        if (!title) return;
        const findRow = (): HTMLElement | null =>
          Array.from(document.querySelectorAll<HTMLElement>('[data-testid="wb-conversation"] article.ask-card')).find(
            (el) => el.querySelector('.ask-row__title')?.textContent?.trim() === title,
          ) ?? null;
        // 已答卡那一行的第一个按钮是「重新回答」；「发送中」那一行（撤回窗口里）不算，等它换成已答卡
        const findReanswer = (row: HTMLElement): HTMLElement | null =>
          row.dataset.state === 'answered' ? row.querySelector<HTMLElement>('.ask-row__actions button') : null;
        const reveal = revealWhenReady(findRow, findReanswer, () => {
          if (pendingReveal.current === reveal) pendingReveal.current = null;
        });
        pendingReveal.current = reveal;
        return;
      }
      // 提醒条里展开这一题；找不到这张卡（不在工作台里、或卡已答完）就只把焦点放到提醒条
      const card = cards.data.waitingCards.find((c) => c.kind === 'ask' && c.title.trim() === question);
      if (card) cards.setExpandedKey(card.key);
      const findReminder = (): HTMLElement | null => document.querySelector<HTMLElement>('.lp-reminder-card');
      if (covering) yieldToPage(findReminder);
      else focusLater(findReminder);
    },
    [cards, covering, onOpenChange, yieldToPage],
  );

  const onJumpToAnoms = useCallback(() => {
    pendingReveal.current?.();
    pendingReveal.current = null;
    WorkersSegment.preload();
    setSegment('workers');
    // 「工人」段从 extras 按需下载：先启动下载，再用 revealWhenReady 等 #lp-anoms 出现后聚焦（#2558）
    const reveal = revealWhenReady(
      () => document.getElementById('lp-anoms'),
      (el) => el,
      () => {
        if (pendingReveal.current === reveal) pendingReveal.current = null;
      },
      'nearest',
    );
    pendingReveal.current = reveal;
  }, [setSegment]);

  const body = (
    <div className={`lead-panel${isDisconnected ? ' is-offline' : ''}`} data-testid="lead-panel" data-segment={segment}>
      <Segmented options={options} value={segment} onChange={setSegment} ariaLabel="面板分段" panelId={panelId} className="lead-panel__tabs" />
      <div id={panelId} role="tabpanel" className="lead-panel__body" aria-label={labels[segment]}>
        {segment === 'requests' ? (
          <RequestsSegment project={project} ws={ws} offline={isDisconnected} onPickAsk={onPickAsk} onJumpToAnoms={onJumpToAnoms} />
        ) : segment === 'workers' ? (
          <WorkersSegment project={project} ws={ws} offline={isDisconnected} onFilled={onFilled} />
        ) : (
          <LazyLeadSegment project={project} ws={ws} board={board} offline={isDisconnected} onFilled={onFilled} />
        )}
      </div>
    </div>
  );

  if (!covering) {
    return (
      <SideSheet open={open} onOpenChange={onOpenChange} title={LEAD_PANEL_TITLE} className="lead-panel-sheet">
        {body}
      </SideSheet>
    );
  }
  if (!open && !modalWanted) return <></>;
  return (
    <LazySheet open={open} onOpenChange={onOpenChange} title={LEAD_PANEL_TITLE} side={side} className="lead-panel-sheet">
      {body}
    </LazySheet>
  );
}

export default LeadPanel;
