import React, { useEffect, useRef, useState } from 'react';
import { useBoard } from '../../../../api/board';
import { countProjectUnhandled } from '../../../../model/counts';
import { YouSection } from './YouSection';
import { SinceSection } from './SinceSection';
import { AnomaliesSection } from './AnomaliesSection';
import { AsksSection } from './AsksSection';
import { FoldsSection } from './FoldsSection';
import { ProgressSection } from '../progress/ProgressSection';
import './status.css';
import './status-narrow.css';

export interface StatusSidebarProps {
  ws: string;
}

/** 页面自己算的窄屏（后果同 status.css 的 1280 断点用法）：量不到时按宽屏算，宽屏本来就不在全文里列工人 */
function isNarrowScreen(): boolean {
  if (typeof window === 'undefined') return false;
  return window.innerWidth < 1280;
}

export const StatusSidebar: React.FC<StatusSidebarProps> = ({ ws }) => {
  const { data: board, isDisconnected } = useBoard();
  const project =
    board?.board?.projects?.find((p) => p.id === ws || p.name === ws) ||
    board?.board?.projects?.[0];

  // 地址里带着 detail=…&from=full 时，是「完整简报」先把位子让给详情（3.7）：全文收起但记着，
  // 详情返回时原样还原并把焦点放回那个工人
  const [fullOpen, setFullOpen] = useState(false);
  /** 从全文里点开详情时记下的工人（行元素的 data-detail-key），返回时把焦点还给它 */
  const backFocusKey = useRef<string | null>(null);
  // 打开或收起完整简报后，焦点落到这个元素上（元素 id）
  const pendingFocusId = useRef<string | null>(null);

  // 详情开着（地址里带着 from=full）时，完整简报让位：它和详情占的是同一块地方（3.7「原地换成工人详情」）
  useEffect(() => {
    const sync = (): void => {
      if (typeof window === 'undefined') return;
      if (/[?&]from=full(&|$)/.test(window.location.hash) || /[?&]from=full(&|$)/.test(window.location.search)) {
        setFullOpen(false);
      }
    };
    sync();
    window.addEventListener('hashchange', sync);
    return () => window.removeEventListener('hashchange', sync);
  }, []);

  useEffect(() => {
    const id = pendingFocusId.current;
    if (!id) return;
    pendingFocusId.current = null;
    const el = document.getElementById(id);
    el?.focus();
    el?.scrollIntoView?.({ block: 'nearest' });
  }, [fullOpen]);

  // 从「完整简报」点开的详情：记下点的是哪位工人（详情关掉时还原全文，焦点回到他）。
  // 全文先不收：点完到地址生效之间还要读完这一下，先收会让点击本身落空。
  useEffect(() => {
    const onClick = (event: MouseEvent): void => {
      const target = event.target instanceof Element ? event.target.closest('li.wr') : null;
      if (!target || !target.closest('.lp-side-full')) return;
      backFocusKey.current = (target.querySelector('.wr-name')?.textContent ?? '').trim() || null;
    };
    const onBack = (): void => {
      setFullOpen(true);
      const name = backFocusKey.current;
      backFocusKey.current = null;
      if (!name) return;
      // 还原后按工人名找那一行并给它焦点（行的名字是等宽文字，整行可点）
      requestAnimationFrame(() => {
        const rows = Array.from(document.querySelectorAll('.lp-side-full li.wr'));
        const row = rows.find((r) => (r.querySelector('.wr-name')?.textContent ?? '').trim() === name);
        if (row instanceof HTMLElement) {
          row.tabIndex = -1;
          row.focus();
        }
      });
    };
    document.addEventListener('click', onClick, true);
    window.addEventListener('ab-detail-back', onBack);
    return () => {
      document.removeEventListener('click', onClick, true);
      window.removeEventListener('ab-detail-back', onBack);
    };
  }, []);

  // 新增异常和首页、新动态是同一个数（model/counts）
  const anomsCount = countProjectUnhandled(project);

  const openFull = (focusId: string) => {
    pendingFocusId.current = focusId;
    setFullOpen(true);
  };

  const closeFull = () => {
    pendingFocusId.current = 'lp-summary-full-btn';
    setFullOpen(false);
  };

  // Esc 一层层关：先让内层（跟进输入框）处理，未处理才收起完整简报
  const handleKeyDown = (e: React.KeyboardEvent<HTMLElement>) => {
    if (e.key === 'Escape' && fullOpen && !e.defaultPrevented) {
      e.preventDefault();
      closeFull();
    }
  };

  return (
    <aside
      className={`lp-side${isDisconnected ? ' is-offline' : ''}${fullOpen ? ' full-open' : ''}`}
      data-testid="status-sidebar"
      onKeyDown={handleKeyDown}
    >
      {/* 断线只由外壳顶上那一条横幅和心跳说，这里不再自画一份（#1648，#1554） */}

      {/* 窄于 1280：摘要；1280 及以上不显示 */}
      <div className="lp-side-summary">
        {anomsCount > 0 && (
          <button
            type="button"
            className="lp-summary-new-anoms ls-t"
            onClick={() => openFull('lp-anoms')}
          >
            <span className="status-mark" data-tone="amber">
              ▲
            </span>
            新增异常 {anomsCount} 处
          </button>
        )}
        <button
          id="lp-summary-full-btn"
          type="button"
          className="lp-summary-full-btn"
          onClick={() => openFull('lp-full-header')}
        >
          完整简报
        </button>
      </div>

      <div className="lp-side-full">
        <div id="lp-full-header" className="lp-full-header" tabIndex={-1}>
          <span className="ls-t">完整简报</span>
          <button type="button" className="lp-full-close-btn" onClick={closeFull}>
            收起全文
          </button>
        </div>

        <div className="lp-side-main">
          {/* 右栏顺序（按要紧程度）：待办 → 异常 → 进度（工人并入，#1438）→ 需求 → 新动态（一行）→ 其余折起 */}
          <YouSection project={project} isDisconnected={isDisconnected} />
          <AnomaliesSection project={project} isDisconnected={isDisconnected} />
          {/* 进度里的工人块是宽屏的工人（1280 起不再单开工人栏）；窄屏现状全文里也用这一份，点开的详情记着从全文来（3.7） */}
          <ProgressSection project={project} ws={ws} isDisconnected={isDisconnected} fromFull={isNarrowScreen()} />
          <AsksSection project={project} ws={ws} isDisconnected={isDisconnected} />
          <SinceSection project={project} ws={ws} oneLine />
          <FoldsSection project={project} ws={ws} />
        </div>
      </div>
    </aside>
  );
};

export default StatusSidebar;
