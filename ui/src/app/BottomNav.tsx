/**
 * 移动端/窄屏底部常驻四入口导航：浮起的图标胶囊（#1634，样稿 A；取值见 docs/design/rules.md「浮动图标导航」）
 *
 * - 窄屏常驻四个入口：「首页」、「待你决定」、「领队」、「更多」（B-shell-130, B-shell-327, B-shell-9502）
 * - 只有图标，名字写在按钮的 aria-label 里；「待你决定」有待处理项（待回答题数 + 未处理待办数，#2396）时带数：「待你决定，8 个问题」
 * - 胶囊 60 高、白底、整圆角、浮起阴影；四项 60×48；当前页 --fill-2 底、图标加粗（样式在 shell.css 的 .bnav）
 * - 数字徽标黑底白字 22 高，挂在图标右上角；断线时变灰
 * - 点击「更多」展开操作抽屉；若进入工单页等更多收纳页，将「更多」标记为选中（B-shell-134）
 *
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import { useMemo } from 'react';
import type { ReactNode } from 'react';
import type { Board } from '../api/types';
import { countBoardTodo } from '../model/asks';
import { useHandledStore } from '../parts/handled/handled';

export interface BottomNavProps {
  board?: Board;
  currentRoute?: string;
  isDisconnected?: boolean;
  onNavigate?: (path: string) => void;
  onOpenMore: () => void;
}

/** 入口按钮的类名：当前页加底色、图标加粗 */
function btnClass(active: boolean): string {
  return active ? 'bnav__btn bnav__btn--active' : 'bnav__btn';
}

/**
 * 入口图标：内联 SVG 线条（不引图标库），颜色跟按钮的字色走（currentColor）。
 * 装饰性：读屏跳过，入口的名字由按钮的 aria-label 提供。filled 时画实心（「更多」的三个点）。
 */
function NavIcon({ filled = false, children }: { filled?: boolean; children: ReactNode }) {
  return (
    <svg className="bnav__svg" viewBox="0 0 24 24" aria-hidden="true" focusable="false" fill={filled ? 'currentColor' : 'none'} stroke={filled ? 'none' : 'currentColor'}>
      {children}
    </svg>
  );
}

export function BottomNav({
  board,
  currentRoute = '',
  isDisconnected = false,
  onNavigate,
  onOpenMore,
}: BottomNavProps) {
  const { handled } = useHandledStore();
  const totalDecide = useMemo(() => countBoardTodo(board, handled), [board, handled]);

  function handleNav(path: string) {
    if (onNavigate) onNavigate(path);
    else if (typeof window !== 'undefined') window.location.hash = path;
  }

  const inboxLabel = totalDecide > 0 ? `待你决定，${totalDecide} 个问题` : '待你决定';

  const isHome = !currentRoute || /^#(\/|home)?$/.test(currentRoute);
  const isInbox = currentRoute.startsWith('#inbox');
  const isLeads = /^#(leads|workbench)/.test(currentRoute);
  const isMoreActive = /^#(issues|ci|resources|machines|roles|models)/.test(currentRoute);

  return (
    <>
      <div className="bnav__fade" data-shell-bottom-nav-fade="true" data-glass-bar="true" aria-hidden="true" />
      <nav id="nav" data-shell-bottom-nav="true" data-glass-bar="true" aria-label="移动端底部导航" className="bnav">
      {/* 1. 首页 */}
      <button type="button" data-nav="home" aria-label="首页" aria-current={isHome ? 'page' : undefined} className={btnClass(isHome)} onClick={() => handleNav('#')}>
        <span className="bnav__label">
          <NavIcon>
            <path d="M3 10.5 12 3l9 7.5V21h-6v-6H9v6H3z" />
          </NavIcon>
        </span>
      </button>

      {/* 2. 待你决定：右上角数字徽标为零时调用方不渲染节点（B-part-counts-9503）；徽标挂在图标右上角（#1370）；数已写进 aria-label，徽标本身读屏跳过 */}
      <button type="button" data-nav="inbox" aria-label={inboxLabel} aria-current={isInbox ? 'page' : undefined} className={btnClass(isInbox)} onClick={() => handleNav('#inbox')}>
        <span className="bnav__label">
          <NavIcon>
            <path d="M4 4h16v12H9l-5 4z" />
          </NavIcon>
          {totalDecide > 0 && (
            <span data-badge-asks="true" aria-hidden="true" className={isDisconnected ? 'bnav__badge bnav__badge--muted' : 'bnav__badge'}>
              {totalDecide}
            </span>
          )}
        </span>
      </button>

      {/* 3. 领队 */}
      <button type="button" data-nav="leads" aria-label="领队" aria-current={isLeads ? 'page' : undefined} className={btnClass(isLeads)} onClick={() => handleNav('#leads')}>
        <span className="bnav__label">
          <NavIcon>
            <circle cx="9" cy="8" r="3.5" />
            <path d="M2.5 20c.6-3.6 3.2-6 6.5-6s5.9 2.4 6.5 6" />
            <circle cx="17" cy="9" r="2.5" />
            <path d="M16 14.2c2.8.2 4.9 2.3 5.5 5.8" />
          </NavIcon>
        </span>
      </button>

      {/* 4. 更多 */}
      <button type="button" data-nav="more" data-entry="more" aria-label="更多" aria-current={isMoreActive ? 'page' : undefined} className={btnClass(isMoreActive)} onClick={onOpenMore}>
        <span className="bnav__label">
          <NavIcon filled>
            <circle cx="5" cy="12" r="1.8" />
            <circle cx="12" cy="12" r="1.8" />
            <circle cx="19" cy="12" r="1.8" />
          </NavIcon>
        </span>
      </button>
    </nav>
    </>
  );
}

export default BottomNav;
