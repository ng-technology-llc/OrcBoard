/**
 * 工作台根：按宽度排栏，用 import.meta.glob 挂各块（每块目录一个 index.tsx）。
 * 1024 起只排一栏对话（最宽 720 居中），页头右边一个「工人和需求」胶囊按钮开关面板（panel/LeadPanel，#1643，#2262 改带字）：
 * ≥1280 和对话并排，1024–1279 盖在对话上；开关按设备记在本机，没有记录时 ≥1280 开着、1024–1279 关着。
 * 面板开关和当前段由这里管，经 panel-control 交给各块：页头「⋯」的「领队设置」打开面板到「领队」段（#1645）。
 * 接口约定：每块 `export default function Block(props: { ws: string })`；
 * 目录不存在的块不挂、不报错；块之间不互相引用，只经看板数据和各自的接口说话。
 * 不变式：画面不引用别的画面；除 as const 外没有类型断言。
 */

import { lazy, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import type { ComponentType, FocusEvent, ReactNode, Ref, RefObject } from 'react';
import { useBoard } from '../../api/board';
import { readStorage, writeStorage } from '../../api/storage';
import { countProjectUnhandled } from '../../model/counts';
import { useWidth } from '../../ui/useWidth';
import {
  NARROW_VIEWS, NARROW_VIEW_LABELS, NARROW_VIEW_SLOTS, PANEL_OPEN_KEY, blockDirOf,
  computeWorkbenchLayout, defaultPanelOpen, dirsInSlot, parseNarrowView, parsePanelOpen, slotOfDir, wsFromHash,
} from './layout';
import type { NarrowView, SlotId } from './layout';
import { WorkbenchCardsContextBox } from './card-focus';
import type { WorkbenchCardsContext } from './card-focus';
import { buildCards, renderCard, useCardState, useOpenCards } from './card-state';
import type { TimelineCard } from './conversation/timeline/buildItems';
// 面板直接引：并排时用不带对话框库的 SideSheet，盖在内容上的 Sheet 和「领队」段由面板自己按需下载。
// 面板单独成懒加载块时，它引的 side/ 部件会落进各画面都下的共用块（#1643，首屏字节预算）
import { LEAD_PANEL_TITLE, LeadPanel, preloadCoveringPanel } from './panel/LeadPanel';
import type { PanelSegment } from './panel/model';
import { usePanelCloseFocus } from './panel-close-focus';
import { WorkbenchPanelContext } from './panel-control';
import type { WorkbenchPanelControl } from './panel-control';
import { useLeadSeenAt } from './side/status/SinceSection';
import './workbench.css';

export interface BlockProps {
  ws: string;
  /**
   * 按题的时刻排进对话的卡（#1197）。只有对话块收，别的时候是 undefined；
   * 由本文件在父层算好交下去，块之间不互相引用。
   */
  cards?: readonly TimelineCard[];
}

type BlockComponent = ComponentType<BlockProps>;

const blockModules: Record<string, unknown> = import.meta.glob('./**/index.tsx', { eager: true });

function isBlockComponent(v: unknown): v is BlockComponent {
  return typeof v === 'function';
}

function loadBlocks(modules: Record<string, unknown>): Map<string, BlockComponent> {
  const out = new Map<string, BlockComponent>();
  for (const [path, mod] of Object.entries(modules)) {
    const dir = blockDirOf(path);
    if (!dir || slotOfDir(dir) === null) continue;
    if (typeof mod !== 'object' || mod === null || !('default' in mod)) continue;
    if (isBlockComponent(mod.default)) out.set(dir, mod.default);
  }
  return out;
}

const BLOCKS = loadBlocks(blockModules);

/** 面板根节点的类名（panel/LeadPanel 给 Sheet 的 className） */
const PANEL_SHEET_CLASS = 'lead-panel-sheet';

/**
 * 手机聊天页（#933 的手机排法，发话和键盘贴底都在里面）：窄于 1024（手机宽度）时 `#leads/<项目>` 和 `#workbench?ws=<项目>`
 * 画同一套（#1641，接 #1531）；1024 及以上两者都走下面的宽屏聊天页（B-shell-002 的分界）。
 * 块式工作台的发话块合入、手机排法并进块以后，删掉这一条。
 */
const PHONE_PAGE_BELOW = 1024;

// 手机聊天页只在窄屏的工作台地址下才用到，挪出首屏（#1244）：宽屏的工作台首屏不下载它
const PhoneWorkbench = lazy(() => import('./phone/PhoneWorkbench').then((mod) => ({ default: mod.PhoneWorkbench })));

function useHash(): string {
  const [hash, setHash] = useState(() => (typeof window === 'undefined' ? '' : window.location.hash));
  useEffect(() => {
    const onChange = () => setHash(window.location.hash);
    window.addEventListener('hashchange', onChange);
    return () => window.removeEventListener('hashchange', onChange);
  }, []);
  return hash;
}

/**
 * 整屏等高：工作台从自己的顶边量到窗口底边（再留出外壳主区的底部页边，窄屏是给底部导航的 72），
 * 顶栏上方的横幅（断线、构建失败）出现或消失、窗口改大小时重新量。
 * 矮视口（高 ≤ 700 且窄于 1280）不写内联高度：这一档由 workbench.css 的矮视口媒体查询改成整页滚（#1252），
 * 内联的 height 会盖过样式里的 height: auto，把整屏等高又装回去。
 */
function useFitHeight(bottomGap: number) {
  const ref = useRef<HTMLDivElement | null>(null);
  useEffect(() => {
    const el = ref.current;
    if (!el) return undefined;
    const fit = () => {
      // 与 workbench.css 的 @media (max-height: 700px) and (max-width: 1279px) 同一口径
      if (window.matchMedia('(max-height: 700px) and (max-width: 1279px)').matches) {
        el.style.height = '';
        return;
      }
      // 顶边按页面坐标量（加上已滚的距离）：视口变矮时浏览器会把聚焦的输入框滚进视野，
      // 按视口坐标量会把滚掉的那段也算进高度，工作台越量越高、整页跟着滚（#1645 量到 430 高时算成 690）
      const top = el.getBoundingClientRect().top + window.scrollY;
      const h = Math.max(320, Math.floor(window.innerHeight - top - bottomGap));
      el.style.height = `${h}px`;
    };
    fit();
    window.addEventListener('resize', fit);
    const ro = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(fit);
    ro?.observe(document.body);
    return () => {
      window.removeEventListener('resize', fit);
      ro?.disconnect();
    };
  }, [bottomGap]);
  return ref;
}

/** 与 cards/cards.css「窄屏展开卡」那条媒体查询同一口径（#1314） */
const TIMELINE_YIELD_MEDIA = '(max-width: 1023px) and (min-height: 701px)';
/** 与同一条规则里藏时间线的条件同一口径：对话栏里有展开着的提醒条 */
const TIMELINE_YIELD_SELECTOR = '.wbk-col-conversation .lp-reminder-expanded:not([hidden])';

/**
 * 时间线这会儿是不是被 cards.css 整段藏起来了（#1314 窄屏展开卡时对话让出，#1331）。
 * 藏起来的时间线不画卡本身：不然页面里留着一份看不见、却还在的卡，「这张卡在不在页面上」就答错了。
 * 直接按 CSS 的条件看页面（媒体查询 + 提醒条展开着），不另记一份状态：点「下一题」时提醒条会收起，
 * 而「哪张卡展开」还记着上一张，只看它会在时间线露出来时把卡也拿掉。
 */
function useTimelineYielded(root: HTMLElement | null): boolean {
  const [yielded, setYielded] = useState(false);
  useEffect(() => {
    if (!root || typeof window.matchMedia !== 'function') return undefined;
    const media = window.matchMedia(TIMELINE_YIELD_MEDIA);
    const check = () => setYielded(media.matches && root.querySelector(TIMELINE_YIELD_SELECTOR) !== null);
    check();
    const observer = new MutationObserver(check);
    observer.observe(root, { subtree: true, childList: true, attributes: true, attributeFilter: ['hidden'] });
    media.addEventListener('change', check);
    return () => {
      observer.disconnect();
      media.removeEventListener('change', check);
    };
  }, [root]);
  return yielded;
}

function renderSlot(slot: SlotId, ws: string, cards: readonly TimelineCard[]): ReactNode[] {
  const out: ReactNode[] = [];
  for (const dir of dirsInSlot(slot)) {
    const Block = BLOCKS.get(dir);
    if (!Block) continue;
    out.push(
      <section key={dir} className="wbk-block" data-block={dir}>
        {/* 对话块另收一份按时刻排好的卡：工作台根在父层算好交下去，两块不互相引用（#1197） */}
        <Block ws={ws} cards={dir === 'conversation/timeline' ? cards : undefined} />
      </section>,
    );
  }
  return out;
}

function colClass(slots: readonly SlotId[]): string {
  return slots.includes('conversation') ? 'lp-conv wbk-col wbk-col-conversation' : `wbk-col wbk-col-${slots.join('-')}`;
}

function NarrowSwitch(props: { view: NarrowView; onChange: (v: NarrowView) => void }) {
  return (
    <nav className="wbk-switch" role="tablist" aria-label="工作台" data-testid="workbench-switch">
      {NARROW_VIEWS.map((v) => (
        <button
          key={v}
          type="button"
          role="tab"
          aria-selected={props.view === v}
          data-view={v}
          className="wbk-switch-btn"
          onClick={() => props.onChange(v)}
        >
          {NARROW_VIEW_LABELS[v]}
        </button>
      ))}
    </nav>
  );
}

/**
 * 页头右边的「工人和需求」胶囊按钮（#2262 改带字）。有无人处理的异常时字后面写琥珀「▲ N」，
 * 悬停说明写打开／收起和 N 处异常在哪里；读屏名字照旧写「工人和需求，N 处异常无人处理」。
 */
function PanelButton(props: { open: boolean; unattended: number; onClick: () => void; buttonRef: Ref<HTMLButtonElement> }) {
  const label = props.unattended > 0 ? `${LEAD_PANEL_TITLE}，${props.unattended} 处异常无人处理` : LEAD_PANEL_TITLE;
  const action = props.open ? `收起「${LEAD_PANEL_TITLE}」面板` : `打开「${LEAD_PANEL_TITLE}」面板`;
  const title = props.unattended > 0 ? `${action}；${props.unattended} 处异常无人处理，列在「工人」段最上面` : action;
  return (
    <button ref={props.buttonRef} type="button" className="wbk-panel-btn" aria-label={label} aria-expanded={props.open} title={title} data-testid="lead-panel-toggle" onClick={props.onClick}>
      <span>{LEAD_PANEL_TITLE}</span>
      {props.unattended > 0 && <span className="wbk-panel-btn__alert status-mark" data-tone="amber" aria-hidden="true">{`▲ ${props.unattended}`}</span>}
    </button>
  );
}

/**
 * 量宽屏页头右边按钮实宽写进 --wbk-aside-w，再按「⋯」左边缘与名字一组中线算出最大宽写进 --wbk-ident-room（#2262）。
 * useLayoutEffect 在画出来之前量（第一帧不跳），ResizeObserver 跟着按钮或页头变宽重算。
 */
function useHeaderAsideRoom(active: boolean, headerRef: RefObject<HTMLDivElement | null>, buttonRef: RefObject<HTMLButtonElement | null>, panel: string, unattended: number, ws: string): void {
  useLayoutEffect(() => {
    const headerEl = headerRef.current;
    const buttonEl = buttonRef.current;
    if (!active || !headerEl || !buttonEl) {
      headerEl?.style.removeProperty('--wbk-aside-w');
      headerEl?.style.removeProperty('--wbk-ident-room');
      return undefined;
    }
    const measure = () => {
      const asideW = buttonEl.getBoundingClientRect().width;
      if (asideW <= 0) return;
      headerEl.style.setProperty('--wbk-aside-w', `${asideW}px`);
      const mainEl = headerEl.querySelector('.wbk-header-main');
      const moreEl = headerEl.querySelector('.wb-head-more');
      if (!mainEl || !moreEl) return headerEl.style.removeProperty('--wbk-ident-room');
      const mainRect = mainEl.getBoundingClientRect();
      const moreRect = moreEl.getBoundingClientRect();
      if (mainRect.width <= 0 || moreRect.width <= 0) return;
      const center = mainRect.left + Math.min(720, mainRect.width) / 2;
      headerEl.style.setProperty('--wbk-ident-room', `${Math.max(0, 2 * (moreRect.left - 8 - center))}px`);
    };
    measure();
    if (typeof ResizeObserver === 'undefined') return undefined;
    const ro = new ResizeObserver(measure);
    ro.observe(buttonEl);
    ro.observe(headerEl);
    return () => ro.disconnect();
  }, [active, headerRef, buttonRef, panel, unattended, ws]);
}

/**
 * 面板开关：按设备记在本机（不分项目）；没有记录时按宽度取默认（≥1280 开、1024–1279 关）。
 * 点按钮、面板的关闭键、Esc 都经 setOpen，记下来；刷新后照记下的。
 */
function usePanelOpen(width: number): [boolean, (open: boolean) => void] {
  const [stored, setStored] = useState<boolean | null>(() => parsePanelOpen(readStorage(PANEL_OPEN_KEY)));
  const setOpen = useCallback((open: boolean) => {
    setStored(open);
    writeStorage(PANEL_OPEN_KEY, open ? 'open' : 'closed');
  }, []);
  return [stored ?? defaultPanelOpen(width), setOpen];
}

/** 还焦点不带滚动：输入框里的滚动位置、页面位置都照旧（#1199 的跨宽度不重建用例量滚动位置） */
function focusBack(el: HTMLElement): void {
  const scrollTop = el.scrollTop;
  el.focus({ preventScroll: true });
  el.scrollTop = scrollTop;
}

interface PanelFocusHandlers {
  markUser: () => void;
  onFocusCapture: (e: FocusEvent) => void;
}

/**
 * 面板打开时面板部件会把焦点放到面板的第一个控件上（点按钮打开时正该这样），这里只管两种例外：
 * - 不是点开的（进页面时、改宽度跨过 1280 时按默认或本机记录开着）：不抢焦点，把这一下还给原来的地方（发送框或页面本身）；
 * - 点开的，但面板里的内容已经先把焦点放回了自己（跟进框挂回来时还原焦点，#1278）：面板部件随后那一下不算，焦点留在那个框里。
 * 只管打开后、用户按下任何键或点任何地方之前的那一下（面板按需下载，打开到真画出来之间隔多久说不准，不按时间算）。
 * 挂在面板外层：面板经传送门渲染时 React 的焦点事件照样冒到这里。
 */
function usePanelFocus(open: boolean): PanelFocusHandlers {
  const userToggled = useRef(false);
  const armed = useRef<{ user: boolean } | null>(null);
  const wasOpen = useRef(false);
  // 布局效果在面板部件放焦点（它的普通效果）之前跑：先记下这次打开是不是用户点的
  useLayoutEffect(() => {
    const opened = open && !wasOpen.current;
    wasOpen.current = open;
    const user = userToggled.current;
    userToggled.current = false;
    if (!open) armed.current = null;
    if (!opened) return undefined;
    armed.current = { user };
    // 面板画出来以后用户自己按键、点东西，焦点再去哪都是用户挪的，不再管（点开面板的那一下在这之前，不算）。
    // 面板还在下载、没画出来时按的键（比如正在发送框里打字）不算：面板画出来那一下照样要把焦点还回去
    const disarm = () => {
      if (document.querySelector(`.${PANEL_SHEET_CLASS}`)) armed.current = null;
    };
    window.addEventListener('keydown', disarm, true);
    window.addEventListener('pointerdown', disarm, true);
    return () => {
      window.removeEventListener('keydown', disarm, true);
      window.removeEventListener('pointerdown', disarm, true);
    };
  }, [open]);
  const markUser = useCallback(() => {
    userToggled.current = true;
  }, []);
  const onFocusCapture = useCallback((e: FocusEvent) => {
    const arm = armed.current;
    if (!arm) return;
    const back = e.relatedTarget;
    const target = e.target;
    if (!arm.user) {
      // 不是点开的：第一下焦点进面板就还回去
      armed.current = null;
      if (back instanceof HTMLElement && back.isConnected) focusBack(back);
      else if (target instanceof HTMLElement) target.blur();
      return;
    }
    // 点开的：焦点从面板里的一个控件被挪到另一个上（面板部件把内容刚还原的焦点挪走），挪回去
    if (back instanceof HTMLElement && e.currentTarget.contains(back) && back !== target && back.isConnected) {
      armed.current = null;
      focusBack(back);
    }
  }, []);
  return { markUser, onFocusCapture };
}

/** 地址里带不带详情参数（detail=task:… 或 worker:…） */
function hasDetailParam(hash: string): boolean {
  const cut = hash.indexOf('?');
  return cut >= 0 && new URLSearchParams(hash.slice(cut + 1)).has('detail');
}

export interface WorkbenchProps {
  /** 不给就从地址取，再不行取看板第一个项目 */
  ws?: string;
}

export function Workbench(props: WorkbenchProps) {
  const hash = useHash();
  const { width } = useWidth();
  const { data: board, isDisconnected } = useBoard();
  const [view, setView] = useState<NarrowView>(() => parseNarrowView(null));
  const [storedOpen, setPanelOpen] = usePanelOpen(width);
  // 进页面时地址里就带着详情（detail=…）：详情侧栏先开着、先登记了 Esc。面板这时再按默认开，Esc 就会先关面板、留下详情。
  // 所以先不开面板，等详情关掉（地址里没了 detail）再按默认或记录开；用户自己点了按钮就不再等。
  const [heldForDetail, setHeldForDetail] = useState(() => hasDetailParam(hash));
  useEffect(() => {
    if (heldForDetail && !hasDetailParam(hash)) setHeldForDetail(false);
  }, [hash, heldForDetail]);
  const panelOpen = storedOpen && !heldForDetail;
  // 面板当前段放在根里：页头「⋯」的「领队设置」要打开面板到「领队」段（#1645）
  const [panelSegment, setPanelSegment] = useState<PanelSegment>('requests');

  const ws = props.ws || wsFromHash(hash) || board?.board?.projects[0]?.id || '';
  const layout = computeWorkbenchLayout(width);
  const loadingBoard = board === undefined;
  const hasPanel = !loadingBoard && layout.panel !== 'none';
  const showPanel = hasPanel && panelOpen;
  // 1024–1279 面板盖在对话上、默认关着：先把盖在内容上的面板部件下好，第一次点开时不用等（≥1280 并排时用不着，不下）
  useEffect(() => {
    if (hasPanel && layout.panel === 'float') preloadCoveringPanel();
  }, [hasPanel, layout.panel]);
  // 面板第一次要开以后就一直挂着（关上只是不显示），免得每开一次重新挂、丢掉里面展开的东西
  const [panelLoaded, setPanelLoaded] = useState(false);
  useEffect(() => {
    if (showPanel) setPanelLoaded(true);
  }, [showPanel]);
  // 第一次看板还没回来：整个工作台只写一行「正在获取看板数据」，不画各块的空状态（#1529）
  const loading = board === undefined;
  const rootRef = useFitHeight(width < 1024 ? 72 : 24);
  const [rootEl, setRootEl] = useState<HTMLDivElement | null>(null);
  const setRoot = useCallback(
    (el: HTMLDivElement | null) => {
      rootRef.current = el;
      setRootEl(el);
    },
    [rootRef],
  );
  const timelineYielded = useTimelineYielded(rootEl);
  const keepFocus = usePanelFocus(!loading && layout.panel !== 'none' && panelOpen);
  const { markUser } = keepFocus;
  const headerRef = useRef<HTMLDivElement | null>(null);
  const panelBoxRef = useRef<HTMLDivElement | null>(null);
  const panelButtonRef = useRef<HTMLButtonElement | null>(null);
  const noteClosing = usePanelCloseFocus(panelOpen, panelBoxRef, panelButtonRef, PANEL_SHEET_CLASS);
  const panelControl = useMemo<WorkbenchPanelControl>(
    () => ({
      openPanel: (segment) => {
        markUser();
        setHeldForDetail(false);
        setPanelSegment(segment);
        setPanelOpen(true);
      },
    }),
    [markUser, setPanelOpen],
  );
  // 「新动态」的起点（离开这个项目的时刻）：窄于 1024 由现状块里的「新动态」记；1024 起现状块收进面板，面板那份只读，
  // 这里替它记，换项目、离开工作台照样记下（#1643）
  useLeadSeenAt(ws, !loading && ws !== '' && layout.panel !== 'none');

  // 答题卡：数据、处理状态、「哪张卡在提醒条处展开」都在这里（父层）算，两块各自读（#1197）
  const project = board?.board?.projects.find((p) => p.id === ws) ?? null;
  const unattended = countProjectUnhandled(project);
  const headerPanelState = showPanel ? layout.panel : 'closed';
  useHeaderAsideRoom(hasPanel, headerRef, panelButtonRef, headerPanelState, unattended, ws);
  const cardsData = useMemo(() => buildCards(project), [project]);
  const { handledActions, onHandled, onUndo, hasNudgeMessage } = useCardState();
  const openCards = useOpenCards(cardsData, handledActions);
  const [expandedKey, setExpandedKey] = useState<string | null>(null);
  const actions = useMemo(() => ({ handledActions, onHandled, onUndo }), [handledActions, onHandled, onUndo]);
  const cardCtx = useMemo<WorkbenchCardsContext>(
    () => ({ data: cardsData, actions, expandedKey, setExpandedKey, hasNudgeMessage, offline: isDisconnected }),
    [cardsData, actions, expandedKey, hasNudgeMessage, isDisconnected],
  );

  // 时间线要的那一份：按题的时刻排好；已经在提醒条处展开的那张只留一行摘要（:118）
  const timelineCards = useMemo<TimelineCard[]>(() => {
    const out: TimelineCard[] = [];
    if (timelineYielded) return out;
    for (const card of cardsData.timelineCards) {
      const summarized = expandedKey !== null && expandedKey === card.key;
      const node = renderCard(card, cardsData, actions, isDisconnected, {
        summarized,
        onSummarizeClick: () => setExpandedKey(null),
      });
      if (node) out.push({ key: card.key, at: card.at ?? null, node });
    }
    return out;
  }, [cardsData, actions, expandedKey, isDisconnected, timelineYielded]);

  // 提醒条里那张卡被答完、或这一栏里没有卡了：收起展开状态，时间线里那张卡回到完整的样子
  useEffect(() => {
    if (expandedKey && !openCards.some((c) => c.key === expandedKey)) setExpandedKey(null);
  }, [expandedKey, openCards, setExpandedKey]);

  if (width < PHONE_PAGE_BELOW && (hash.startsWith('#leads/') || hash.startsWith('#workbench')) && !loading) {
    return <PhoneWorkbench ws={ws} />;
  }

  const header = loading ? [] : renderSlot('header', ws, timelineCards);

  // 窄于 1024：一栏，底部切换选哪些位置；1024 起只有对话一栏；看板还没到时不排栏
  const columns: readonly (readonly SlotId[])[] = loading ? [] : layout.switcher ? [NARROW_VIEW_SLOTS[view]] : layout.columns;

  return (
    <WorkbenchCardsContextBox.Provider value={cardCtx}>
      <WorkbenchPanelContext.Provider value={panelControl}>
      <div ref={setRoot} className="wbk-root" data-testid="workbench" data-layout={layout.kind} data-ws={ws}>
        {loading ? (
          <p
            data-testid="workbench-loading"
            role="status"
            style={{ margin: 0, padding: '24px', fontSize: '15px', color: 'var(--ink-2, #4D4943)' }}
          >
            正在获取看板数据
          </p>
        ) : (
          <>
            {(header.length > 0 || hasPanel) && (
              <div ref={headerRef} className="wbk-header" data-panel={headerPanelState}>
                <div className="wbk-header-main">{header}</div>
                {hasPanel && (
                  <div className="wbk-header-aside">
                    <PanelButton
                      buttonRef={panelButtonRef}
                      open={panelOpen}
                      unattended={unattended}
                      onClick={() => {
                        keepFocus.markUser();
                        setHeldForDetail(false);
                        setPanelOpen(!panelOpen);
                      }}
                    />
                  </div>
                )}
              </div>
            )}
            <div className="wb-bench wbk-body" data-panel={showPanel ? layout.panel : 'closed'}>
              {columns.map((slots) => (
                // 对话栏的 key 固定为 conversation：跨 1024 从带现状摘要变成只有对话时它是同一个节点，里面的输入框不重建（#1199）
                <div key={slots.includes('conversation') ? 'conversation' : slots.join('+')} className={colClass(slots)} data-slot={slots.join('+')}>
                  {slots.flatMap((s) => renderSlot(s, ws, timelineCards))}
                </div>
              ))}
              {hasPanel && (showPanel || panelLoaded) && (
                <div ref={panelBoxRef} className="wbk-panel" onFocusCapture={keepFocus.onFocusCapture}>
                  <LeadPanel
                    ws={ws}
                    open={panelOpen}
                    segment={panelSegment}
                    onSegmentChange={setPanelSegment}
                    onOpenChange={(next) => {
                      keepFocus.markUser();
                      if (!next) noteClosing();
                      setPanelOpen(next);
                    }}
                  />
                </div>
              )}
            </div>
            {layout.switcher && <NarrowSwitch view={view} onChange={setView} />}
          </>
        )}
      </div>
      </WorkbenchPanelContext.Provider>
    </WorkbenchCardsContextBox.Provider>
  );
}

export default Workbench;
