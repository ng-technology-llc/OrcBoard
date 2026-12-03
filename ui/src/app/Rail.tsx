/**
 * 宽屏侧栏卡（#1633，样稿 A；取值见 docs/design/rules.md「部件」的侧栏卡）
 *
 * 一张浮起的白卡：264 宽、离视口边 16、24 圆角、卡片阴影。从上到下：
 * - 品牌名，下一行小字心跳（心跳的各种状态照旧，只换位置）
 * - 主导航四项（首页、待你决定 N、工单、CI 队列），每项带线条图标，当前页 --fill-2 底；
 *   「待你决定」后面的数字黑字，红只给「待你回答」的字和记号
 * - 领队一段独立纵向滚动：段首「领队」是导航项（样稿 DeskLeads，#1772），点了进领队列表 #leads，在 #leads 时选中；
 *   每行 28 圆头像（字由 model/avatarText 算，同领队列表，#1761）、名字（放不下折行写全，样稿 DeskChat，#1772）、
 *   钉子位（每行固定 28 宽，#1939）、行尾只留「记号 数字」（「● 3」「✻ 6」「–」），完整状态词写进 aria-label；
 *   置顶的行常显实心钉，其余悬停或键盘进到行里才显空心钉；置顶的排前，未设领队的项目一组列在下面（照旧写「– 空闲」）
 * - 底部两个圆形图标按钮：存储清理（可清理项数写在角上）、模型设置，aria-label 是全名
 * - 样式全部在 shell.css；左栏宽度由 railWidth 给（固定 264），只能写在行内
 *
 * 动画（#1940）：置顶、取消时行 FLIP 位移 200ms、钉子填色 150ms（置顶时再「按下去」一下），都用 Web Animations 在提交后起
 *（行挪位是 DOM 节点被移动，CSS 过渡会丢，所以不用过渡）；prefers-reduced-motion: reduce 时一概不起，一帧到位。
 *
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import { Fragment, useLayoutEffect, useMemo, useRef, type KeyboardEvent, type RefObject } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { BOARD_QUERY_KEY } from '../api/board';
import { useUsage } from '../api/endpoints/usage';
import type { Board } from '../api/types';
import { railPinAction } from '../actions/rail-pin';
import { useAction } from '../actions/useAction';
import { computeProjectCounts, countsOf } from '../model/counts';
import { orderLeads, railPinsOf } from '../model/rail-order';
import { countsWithHandled, leadRailHref, leadStatusWord, type StatusTone } from '../model/status';
import { useHandledStore } from '../parts/handled/handled';
import { avatarText } from '../model/avatarText';
import { heldCount } from '../overlays/machines/machinesModel';
import { PinIcon } from '../parts/PinIcon';
import { Text } from '../parts/Text';
import { CircleButton } from '../ui/CircleButton';
import { HeartbeatText } from './Heartbeat';
import { LoadErrorBoundary } from './LoadError';
import { lazyScreen } from './lazy-screen';
import { resolveRoute } from './router';
import type { UsageStripProps } from './UsageStrip';

// 有可用账号的工具有了回包再按需加载用量条，避免把 model/usage.ts 里的面板格式化函数拉进首屏（#2286）
const UsageStrip = lazyScreen<UsageStripProps>(() => import('./UsageStrip'), {
  placeholder: null,
  sync: true,
});

export interface RailProps {
  board?: Board;
  currentRoute?: string;
  isDisconnected?: boolean;
  railWidth?: number;
  onNavigate?: (path: string) => void;
  onOpenResources?: () => void;
  onOpenModels?: () => void;
}

interface LeaderItem {
  id: string;
  name: string;
  /** 点领队按钮去的地址：待办去待你决定页上那一项（#1508），其余去领队页 */
  href: string;
  hasLead: boolean;
  statusText: string;
  symbol: string;
  tone: StatusTone;
  /** 置顶的领队排在最前（#1503） */
  pinned: boolean;
}

const ROW_MS = 200;
const PIN_MS = 150;

/**
 * 置顶和取消时的动画（#1940）：每次提交后量各行的位置（offsetTop，不含变换），顺序变了或置顶数变了，
 * 位置挪了的行从旧位置滑到新位置（FLIP，其余行一起让位）；某位领队的置顶状态变了，钉子填色渐变，置顶时再按下去一下。
 * 第一次提交、减少动态、没有 Web Animations 的环境（单元测试）都不起动画。
 */
function useRailMotion(listRef: RefObject<HTMLDivElement | null>, leaders: LeaderItem[]): void {
  const prev = useRef<{ order: string; tops: Map<string, number>; pinned: Map<string, boolean> } | null>(null);
  useLayoutEffect(() => {
    const list = listRef.current;
    if (!list) return;
    const rows = new Map<string, HTMLElement>();
    for (const el of list.querySelectorAll<HTMLElement>('[data-lead-row]')) rows.set(el.dataset.leadRow ?? '', el);
    const now = {
      order: leaders.map((l) => l.id).join(),
      tops: new Map(Array.from(rows, ([id, el]) => [id, el.offsetTop])),
      pinned: new Map(leaders.map((l) => [l.id, l.pinned])),
    };
    const before = prev.current;
    prev.current = now;
    const still = typeof window.matchMedia === 'function' && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (!before || still || typeof list.animate !== 'function') return;
    const flipped = before.order !== now.order || leaders.some((l) => before.pinned.get(l.id) !== l.pinned);
    for (const [id, row] of rows) {
      const from = before.tops.get(id);
      const to = now.tops.get(id);
      if (flipped && from !== undefined && to !== undefined && Math.abs(from - to) > 0.5) {
        row.animate({ transform: [`translateY(${from - to}px)`, 'none'] }, { duration: ROW_MS, easing: 'ease-out' });
      }
      const lead = leaders.find((l) => l.id === id);
      const was = before.pinned.get(id);
      if (!lead || was === undefined || was === lead.pinned) continue;
      const button = row.querySelector('[data-pin-toggle]');
      button?.querySelector('path')?.animate({ fillOpacity: lead.pinned ? [0, 1] : [1, 0] }, { duration: PIN_MS, easing: 'ease-out' });
      if (lead.pinned) button?.querySelector('svg')?.animate({ transform: ['scale(0.75)', 'scale(1)'] }, { duration: PIN_MS, easing: 'ease-out' });
    }
  });
}

/** 红、蓝、琥珀三档加粗、有自己的颜色；其余用默认的 --ink-2 灰 */
const BOLD_TONES: ReadonlySet<StatusTone> = new Set<StatusTone>(['red', 'amber', 'blue']);

/**
 * 领队行内的键盘移动（#1540）：钉子不占 Tab 停点，每位领队只有名字一个停点；
 * 在名字上按右方向键到钉子，在钉子上按左方向键回到名字。回车／空格由按钮自己处理。
 */
function onLeadNameKeyDown(event: KeyboardEvent<HTMLButtonElement>): void {
  if (event.key !== 'ArrowRight') return;
  const pin = event.currentTarget.nextElementSibling;
  if (pin instanceof HTMLButtonElement) {
    event.preventDefault();
    pin.focus();
  }
}

function onLeadPinKeyDown(event: KeyboardEvent<HTMLButtonElement>): void {
  if (event.key !== 'ArrowLeft') return;
  const name = event.currentTarget.previousElementSibling;
  if (name instanceof HTMLButtonElement) {
    event.preventDefault();
    name.focus();
  }
}

/** 导航按钮的类名：激活态加粗、选中底色；其余修饰词由调用处给。 */
function btnClass(active: boolean, ...extra: string[]): string {
  return ['rail__btn', active ? 'rail__btn--active' : '', ...extra].filter((c) => c !== '').join(' ');
}

/**
 * 状态词的类名：红、蓝、琥珀三档加粗并带自己的颜色类；断线时颜色一律收回灰（不加颜色类），加粗照旧。
 * 文字与阶梯都来自 model/status 的 leadStatusWord（与领队列表同一个函数），数字全部来自 countsOf（B-part-counts-016 等）。
 */
function statusClass(tone: StatusTone, isDisconnected: boolean): string {
  if (!BOLD_TONES.has(tone)) return 'rail__status';
  return isDisconnected ? 'rail__status rail__status--bold' : `rail__status rail__status--bold rail__status--${tone}`;
}

/**
 * 行尾的「记号 数字」（样稿 A）：状态词里的数字跟在记号后面（「● 3」「✻ 6」），没有数字的只写记号（「◆」「–」）。
 * 完整的状态词写在按钮的 aria-label 里，读屏照旧读得到「待你回答 3」。
 */
export function shortStatus(symbol: string, statusText: string): string {
  const num = /\d+/.exec(statusText);
  return num ? `${symbol} ${num[0]}` : symbol;
}

/**
 * 领队行的 28 圆头像：字由 model/avatarText 算，和领队列表、聊天页页头同一套（#1761；读屏跳过，名字在旁边）。
 * 源码里排在名字后面、样式上 order:-1 画在最前：名字仍是行里的第一个子元素，按它找名字的地方不用改；
 * 两个字母由样式从 data-initials 画出来（::before），不进行的文字，行的文字仍只有名字和状态。
 */
function Avatar({ name }: { name: string }) {
  return (
    <span className="rail__avatar" data-rail-avatar="true" data-initials={avatarText(name)} aria-hidden="true" />
  );
}

/**
 * 主导航和底部圆按钮的线条图标（样稿 A 的画法），颜色跟按钮的字色走；装饰性，名字在按钮的字或 aria-label 里。
 * 每个图标写成一条 path 的 d（圆、圆角矩形换成弧线命令，画出来一样）：比一个个 <path>/<circle> 元素省首屏字节（#1298 的余量）。
 */
const ICONS = {
  home: 'M4 11l8-7 8 7v8a1 1 0 0 1-1 1h-4.5v-6h-5v6H5a1 1 0 0 1-1-1z',
  inbox: 'M4 13l2.5-7h11L20 13v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1zM4 13h4.5l1 2h5l1-2H20',
  issues: 'M8 6h12M8 12h12M8 18h12M3.2 6a.8.8 0 1 0 1.6 0a.8.8 0 1 0-1.6 0M3.2 12a.8.8 0 1 0 1.6 0a.8.8 0 1 0-1.6 0M3.2 18a.8.8 0 1 0 1.6 0a.8.8 0 1 0-1.6 0',
  ci: 'M4 12a8 8 0 0 1 13.7-5.6L20 9M20 4v5h-5M20 12a8 8 0 0 1-13.7 5.6L4 15M4 20v-5h5',
  roles: 'M9 5a3 3 0 1 0 0 6a3 3 0 1 0 0-6zM3 19a6 6 0 0 1 12 0M16 5.5a2.5 2.5 0 0 1 0 5M18 13.5a5 5 0 0 1 3 4.5',
  resources: 'M6.5 5h11a3 3 0 0 1 3 3v8a3 3 0 0 1-3 3h-11a3 3 0 0 1-3-3V8a3 3 0 0 1 3-3zM3.5 13h17M15.6 16a.9.9 0 1 0 1.8 0a.9.9 0 1 0-1.8 0',
  leads: 'M6 5h12a2.5 2.5 0 0 1 2.5 2.5v7a2.5 2.5 0 0 1-2.5 2.5h-7l-4.5 3.5V17H6a2.5 2.5 0 0 1-2.5-2.5v-7A2.5 2.5 0 0 1 6 5z',
  machines: 'M5 4.5h14a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-8a2 2 0 0 1 2-2zM8.5 20h7M12 16.5V20',
  models: 'M4 7h10M18 7h2M4 17h4M12 17h8M14 7a2 2 0 1 0 4 0a2 2 0 1 0-4 0M8 17a2 2 0 1 0 4 0a2 2 0 1 0-4 0',
} as const;

function RailIcon({ name }: { name: keyof typeof ICONS }) {
  return (
    <svg className="rail__icon" viewBox="0 0 24 24" width="20" height="20" aria-hidden="true" focusable="false"
      fill="none" stroke="currentColor" strokeWidth={1.8} strokeLinecap="round" strokeLinejoin="round">
      <path d={ICONS[name]} />
    </svg>
  );
}

/** 主导航五项：地址、名字、图标；「待你决定」后面带数（「角色与模型」#2675） */
const NAV_ITEMS = [
  { key: 'home', path: '#', label: '首页' },
  { key: 'inbox', path: '#inbox', label: '待你决定' },
  { key: 'issues', path: '#issues', label: '工单' },
  { key: 'ci', path: '#ci', label: 'CI 队列' },
  { key: 'roles', path: '#roles', label: '角色与模型' },
] as const;

export function Rail({
  board,
  currentRoute = '',
  isDisconnected = false,
  railWidth = 264,
  onNavigate,
  onOpenResources,
  onOpenModels,
}: RailProps) {
  const counts = useMemo(() => countsOf(board), [board]);
  // 本机已点「已处理」的待办不再让这一行亮「待办」（#2600）
  const { handled } = useHandledStore();
  const totalAsks = counts.asking;
  const decideCount = counts.resourcesDecide ?? 0;
  const machinesHeldCount = useMemo(() => heldCount(board), [board]);

  const { data: usage } = useUsage({ enabled: false });
  const hasUsage = usage?.tools.some((t) => t.accounts.length > 0) ?? false;

  const queryClient = useQueryClient();
  const remote = board?.access?.remote === true;
  // 整排领队共用一个动作：冷却设为 0，不然置顶一位后马上点另一位会被 450 毫秒冷却吞掉；连点同一个由点击处的 isLoading 挡住
  const pin = useAction(railPinAction, {
    isOffline: isDisconnected,
    device: { remote },
    cooldownMs: 0,
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: BOARD_QUERY_KEY });
    },
  });

  const { leaders, nonLeaders } = useMemo(() => {
    const projs = board?.board?.projects || [];
    const pins = railPinsOf(board);
    const pinned = new Set(pins);
    const withLead: LeaderItem[] = [];
    const withoutLead: LeaderItem[] = [];

    for (const p of projs) {
      const name = p.name || p.id;
      const pc = countsWithHandled(p, counts.byProject[p.id] ?? computeProjectCounts(p), handled);
      const s = leadStatusWord(p, isDisconnected, pc);
      const item: LeaderItem = {
        id: p.id,
        name,
        href: leadRailHref(p),
        hasLead: Boolean(p.lead),
        pinned: pinned.has(p.id),
        statusText: s.word,
        symbol: s.mark,
        tone: s.tone,
      };
      if (p.lead) withLead.push(item);
      else withoutLead.push(item);
    }
    // 置顶的在前（按置顶先后），其余按名字；未设领队的项目只按名字（领队列表页共用 model/rail-order）
    withoutLead.sort((a, b) => a.name.localeCompare(b.name, 'zh-CN'));
    return { leaders: orderLeads(withLead, pins), nonLeaders: withoutLead };
  }, [board, isDisconnected, counts, handled]);
  const pinnedCount = leaders.filter((l) => l.pinned).length;
  const listRef = useRef<HTMLDivElement>(null);
  useRailMotion(listRef, leaders);

  function handleNav(path: string) {
    if (onNavigate) onNavigate(path);
    else if (typeof window !== 'undefined') window.location.hash = path;
  }

  const isCurrent = (path: string) => {
    if (path === '#' || path === '#/' || path === '') {
      return currentRoute === '' || currentRoute === '#' || currentRoute === '#/';
    }
    return currentRoute.startsWith(path);
  };
  // 「领队」只在领队列表页选中；聊天页 #leads/<ws> 选中的是那一行领队
  const leadsActive = currentRoute === '#leads' || currentRoute.startsWith('#leads?');
  // 当前地址里的领队编号（照 router 的解析：#leads/<ws>、#workbench?ws=<ws>、项目页 #<ws>），和 lead.id 相等才选中；
  // #inbox/<项>、#issues/<ws> 不选中领队，那一页导航上的项才是当前项（#2470）
  const { routeId, params } = resolveRoute(currentRoute, []);
  const currentLeadId = routeId === 'workbench' || routeId === 'project' ? params.ws : undefined;

  return (
    <aside data-shell-rail="true" className="rail" style={{ width: `${railWidth}px` }}>
      <div className="rail__brand">
        <span className="rail__title">OrcBoard</span>
        <div className="rail__heartbeat">
          <HeartbeatText board={board} isDisconnected={isDisconnected} isMobile={false} />
        </div>
      </div>
      {hasUsage && (
        <LoadErrorBoundary fallback={<></>}>
          <UsageStrip variant="rail" />
        </LoadErrorBoundary>
      )}
      <nav aria-label="宽屏主导航" className="rail__list rail__nav">
        {NAV_ITEMS.map((item) => {
          const active = isCurrent(item.path);
          return (
            <button key={item.key} type="button" data-nav={item.key} className={btnClass(active)}
              aria-current={active ? 'page' : undefined} onClick={() => handleNav(item.path)}>
              <RailIcon name={item.key} />
              <span className="rail__label"><Text>{item.label}</Text></span>
              {item.key === 'inbox' && totalAsks > 0 && (
                <span data-badge-asks="true" className={isDisconnected ? 'rail__badge rail__badge--muted' : 'rail__badge'}>
                  {totalAsks}
                </span>
              )}
            </button>
          );
        })}
      </nav>

      <div data-rail-scroll-area="true" className="rail__scroll">
        <button type="button" data-nav="leads" className={btnClass(leadsActive, 'rail__btn--section')}
          aria-current={leadsActive ? 'page' : undefined} onClick={() => handleNav('#leads')}>
          <RailIcon name="leads" />
          <span className="rail__label"><Text>领队</Text></span>
        </button>
        <div className="rail__list" ref={listRef}>
          {leaders.map((lead, index) => {
            const active = currentLeadId === lead.id;
            return (
              <Fragment key={lead.id}>
                <div className="rail__lead-row" data-lead-row={lead.id}>
                  <button
                    type="button"
                    data-lead-item={lead.id}
                    aria-label={lead.pinned ? `${lead.name}，已置顶，${lead.statusText}` : `${lead.name}，${lead.statusText}`}
                    className={btnClass(active, 'rail__btn--lead')}
                    aria-current={active ? 'page' : undefined}
                    onClick={() => handleNav(lead.href)}
                    onKeyDown={onLeadNameKeyDown}
                  >
                    <span className="rail__name">
                      <Text>{lead.name}</Text>
                    </span>
                    <Avatar name={lead.name} />
                    <span data-status-word="true" className={statusClass(lead.tone, isDisconnected)}>
                      {shortStatus(lead.symbol, lead.statusText)}
                    </span>
                  </button>
                  <button
                    type="button"
                    data-pin-toggle={lead.id}
                    className="rail__pin"
                    aria-label={`置顶 ${lead.name}`}
                    aria-pressed={lead.pinned}
                    title={lead.pinned ? '取消置顶' : '置顶'}
                    tabIndex={-1}
                    disabled={pin.disabled}
                    onKeyDown={onLeadPinKeyDown}
                    onClick={() => {
                      // 请求在途时不再发（连点同一个）；不用 disabled：按钮一停用，键盘焦点就掉到页面上
                      if (pin.isLoading) return;
                      void pin.run({ ws: lead.id, pinned: !lead.pinned });
                    }}
                  >
                    <PinIcon solid={lead.pinned} />
                  </button>
                </div>
                {lead.pinned && index === pinnedCount - 1 && index < leaders.length - 1 && (
                  <div className="rail__pin-rule" data-pin-rule="true" aria-hidden="true" />
                )}
              </Fragment>
            );
          })}
          {pin.errorMessage && (
            <p role="alert" className="rail__hint" data-pin-error="true">{pin.errorMessage}</p>
          )}
          {nonLeaders.length > 0 && (
            <>
              <div className="rail__section rail__section--gap">项目</div>
              {nonLeaders.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  data-project-item={item.id}
                  className={btnClass(currentRoute === `#${item.id}`, 'rail__btn--lead')}
                  onClick={() => handleNav(`#${item.id}`)}
                >
                  <span className="rail__name"><Text>{item.name}</Text></span>
                  <Avatar name={item.name} />
                  <span className="rail__status">– 空闲</span>
                </button>
              ))}
            </>
          )}
        </div>
      </div>

      <div data-rail-bottom="true" className="rail__foot">
        <CircleButton
          data-action="resources"
          aria-label="存储清理"
          className="rail__foot-btn rail__foot-btn--res"
          onClick={() => {
            if (onOpenResources) onOpenResources();
            else handleNav('#resources');
          }}
        >
          <RailIcon name="resources" />
          {decideCount > 0 && (
            <span data-badge-idle="true" className="rail__count" aria-hidden="true">
              {decideCount}
            </span>
          )}
        </CircleButton>
        {/* #2621：有不确定或未送达条目时显示条数角标；机器连不上不算 */}
        <CircleButton
          data-action="machines"
          aria-label={
            machinesHeldCount > 0
              ? `远程机器，${machinesHeldCount} 条话没送准` // copy-ok: 单子「要做的」原文（#2621）
              : '远程机器'
          }
          className="rail__foot-btn"
          onClick={() => handleNav('#machines')}
        >
          <RailIcon name="machines" />
          {machinesHeldCount > 0 && (
            <span data-badge-machines="true" className="rail__count" aria-hidden="true">
              {machinesHeldCount}
            </span>
          )}
        </CircleButton>
        <CircleButton
          data-action="models"
          aria-label="模型设置"
          className="rail__foot-btn"
          onClick={() => {
            if (onOpenModels) onOpenModels();
            else handleNav('#models');
          }}
        >
          <RailIcon name="models" />
        </CircleButton>
      </div>
    </aside>
  );
}

export default Rail;
