/**
 * 全局吸顶顶栏与窄屏页头
 *
 * 规范：照验收标准：
 * - 页面首个 Tab 键焦点为「跳到主要内容」无障碍跳转链接（B-shell-9510）
 * - 窄屏吸顶展示当前页名与心跳，正文不重复页名（B-shell-037, B-shell-128, B-shell-326）
 * - 窄屏页头照样稿 A（#1635）：页名居中，下一行心跳；左右各留一个 44 的位置给各页放圆形按钮（start / end，默认空）；
 *   不画线，底色是页面底 --canvas；顶部安全区由 shell.css 在外壳根节点上让出（--safe-top）
 * - 窄屏工作台展示项目名并提供返回按钮，点击后退回列表（B-shell-136）；返回键是左边位置上的圆形按钮（#1646，样稿 A）
 * - 窄屏页头中间和右边那个位置可以由页面填（ui/TopBarSlots 的 TopBarFill，#1646）：手机聊天页填头像、名字、一行状态和
 *   「工人和需求」圆按钮。外壳和页面是兄弟，页面的状态（面板开没开）留在页面里，按钮经 portal 画进顶栏的位置
 * - 远程访问展示「远程」标记，只读模式展示「只读」标记（B-resources-255, B-shell-439）
 * - 样式全部在 topbar.css（自 shell.css 拆出），这里只写类名
 *
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import { useLayoutEffect, useRef, type ReactNode } from 'react';
import type { Board } from '../api/types';
import { isCenterFilled, setCenterNode, setEndNode, useTopBarSlots } from '../ui/TopBarSlots';
import { HeartbeatText } from './Heartbeat';
import './topbar.css';

/** 返回键上的图标：22 的线条左箭头（同样稿 A） */
function BackIcon() {
  return (
    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false">
      <path d="M15 5l-7 7 7 7" />
    </svg>
  );
}

export interface TopBarProps {
  board?: Board;
  pageTitle?: string;
  isWorkbench?: boolean;
  /**
   * 项目页：顶栏这一份名字不当标题。项目页自己的页头已经有一个项目名的 h1（`Head.tsx` 的 `.head-name`），
   * 同一页两个同名一级标题会让按名字定位既有用例命中两个元素（B-workbench-325），读屏也会重复（#1192）。
   */
  isProject?: boolean;
  projectName?: string;
  isDisconnected?: boolean;
  showNav?: boolean;
  onBack?: () => void;
  /** 窄屏页头左边那个 44 的位置（返回、面板等圆形按钮）；默认空 */
  start?: ReactNode;
  /** 窄屏页头右边那个 44 的位置；默认空 */
  end?: ReactNode;
}

export function TopBar({
  board,
  pageTitle = '首页',
  isWorkbench = false,
  isProject = false,
  projectName,
  isDisconnected = false,
  showNav = false,
  onBack,
  start,
  end,
}: TopBarProps) {
  const headRef = useRef<HTMLElement>(null);
  useTopBarSlots();

  // 量窄屏玻璃页头和底部导航占的高，写进 [data-shell-root] 的 --shell-head-h / --shell-nav-h（#2346）。
  // TopBar 是 Shell 的子组件，此 useLayoutEffect 早于 Shell 内 useSoftKeyboard 的恢复滚动执行，
  // 键盘收起时主区已带着 --shell-nav-h 的下内边距，scrollTop 不会被夹小。
  useLayoutEffect(() => {
    const head = headRef.current;
    const root = head?.closest('[data-shell-root]');
    if (!(root instanceof HTMLElement)) return undefined;
    const nav = showNav ? root.querySelector('[data-shell-bottom-nav]') : null;
    const set = (k: string, v: number) => root.style.setProperty(k, `${Math.round(v * 100) / 100}px`);
    const sync = () => {
      set('--shell-head-h', head?.getBoundingClientRect().height || 0);
      const nh = nav?.getBoundingClientRect().height || 0;
      set('--shell-nav-h', nav && nh > 0 ? nh + (Number.parseFloat(getComputedStyle(nav).bottom) || 0) : 0);
    };
    sync();
    const ro = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(sync);
    for (const el of [root, head, nav]) if (el) ro?.observe(el);
    return () => {
      ro?.disconnect();
      root.style.removeProperty('--shell-head-h');
      root.style.removeProperty('--shell-nav-h');
    };
  }, [showNav]);

  const isRemote = Boolean(board?.access?.remote);
  const isReadonly = Boolean(board?.readonly);
  // 项目页的 h1 由页头担当，顶栏这一份只写页名：一个页面只留一个一级标题
  const TitleTag = isProject ? 'div' : 'h1';

  function handleBack() {
    if (onBack) {
      onBack();
    } else if (typeof window !== 'undefined') {
      window.location.hash = '#';
    }
  }

  const title = (
    <TitleTag data-page-title="true" className="topbar__title">
      {isWorkbench && projectName ? projectName : pageTitle}
    </TitleTag>
  );

  // 中间由页面填着（手机聊天页）：不画默认的页名和心跳，顶栏就是聊天页的页头
  const filled = isWorkbench && isCenterFilled();

  return (
    <header ref={headRef} data-shell-topbar="true" data-glass-bar="true" className={filled ? 'topbar topbar--narrow topbar--bench lp-bench-head' : 'topbar topbar--narrow'}>
      <div className="topbar__slot" data-topbar-slot="start">
        {isWorkbench && (
          <button
            type="button"
            data-bench-back="true"
            aria-label="返回领队列表"
            onClick={handleBack}
            className="circle-btn topbar__back"
          >
            <BackIcon />
          </button>
        )}
        {start}
      </div>

      {/* 页名居中，下一行心跳；「只读」「远程」跟在心跳后面。页面填的内容经 portal 画在这个节点里 */}
      <div className="topbar__center" ref={setCenterNode}>
        {filled ? null : (
          <>
            {title}
            <div className="topbar__sub">
              <HeartbeatText
                board={board}
                isDisconnected={isDisconnected}
                isMobile={true}
                readonly={isReadonly}
                isRemote={isRemote}
              />
            </div>
          </>
        )}
      </div>

      <div className="topbar__slot" data-topbar-slot="end" ref={setEndNode}>
        {end}
      </div>
    </header>
  );
}

export default TopBar;
