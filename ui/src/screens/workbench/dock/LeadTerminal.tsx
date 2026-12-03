/**
 * 面板「领队」段里的「领队在做什么」（原 ≥2880 停靠栏，#1418；#1643 起停靠栏去掉，所有宽度都在面板里）。
 * 点了某个工人（地址里 detail=worker:<窗格>），换成「<工人名> 在做什么」；关掉工人详情，换回领队。
 * 只选看谁，画法是详情侧栏也用的同一个部件 overlays/detail/DoingPane。
 * 设计：#1621 方案 2.2「领队」段；只看不发，不放输入框。
 * 不变式：除 as const 外没有类型断言。
 */

import { useEffect, useState, type JSX } from 'react';
import { useBoard } from '../../../api/board';
import { getProjectWorkers } from '../../../model/counts';
import { DoingPane } from '../../../overlays/detail/DoingPane';

export interface LeadTerminalProps {
  ws: string;
}

const LEAD_TITLE = '领队在做什么'; // copy-ok: 标题照单子 #1418 的原话

/** 地址里 detail=worker:<窗格> 的窗格；没有或不是工人详情时为空串。 */
function workerPaneOfHash(hash: string): string {
  const query = hash.includes('?') ? hash.slice(hash.indexOf('?')) : '';
  const raw = new URLSearchParams(query).get('detail') ?? '';
  return raw.startsWith('worker:') ? raw.slice('worker:'.length).trim() : '';
}

/**
 * 当前点开的工人窗格。详情侧栏自己关闭时用 history.replaceState 去掉 detail 参数，这不会触发 hashchange，
 * 所以除了听 hashchange，还要隔一小会儿对一次地址（值没变时不重画）。
 */
const HASH_CHECK_MS = 200;

function useDetailWorkerPane(): string {
  const read = (): string => (typeof window === 'undefined' ? '' : workerPaneOfHash(window.location.hash));
  const [pane, setPane] = useState<string>(read);
  useEffect(() => {
    const sync = (): void => setPane(read());
    window.addEventListener('hashchange', sync);
    const timer = setInterval(sync, HASH_CHECK_MS);
    sync();
    return () => {
      window.removeEventListener('hashchange', sync);
      clearInterval(timer);
    };
  }, []);
  return pane;
}

/** 这位领队（或点开的工人）此刻在做什么（只读）。没有领队或没有窗格时写一句为什么。 */
export function LeadTerminal({ ws }: LeadTerminalProps): JSX.Element {
  const { data } = useBoard();
  const project = data?.board?.projects?.find((p) => p.id === ws || p.name === ws) ?? data?.board?.projects?.[0];
  const detailPane = useDetailWorkerPane();
  const worker = detailPane === '' ? undefined : getProjectWorkers(project).find((a) => a.pane === detailPane);
  const pane = worker?.pane ?? project?.lead?.pane ?? '';
  const title = worker ? `${worker.name} 在做什么` : LEAD_TITLE; // copy-ok: 标题照单子 #1418 的原话
  const status = worker ? worker.status : project?.lead?.status;
  return (
    <DoingPane
      pane={pane}
      title={title}
      status={status}
      noPaneNote={worker ? '这位工人没有窗格' : '这位领队没有窗格'}
    />
  );
}

export default LeadTerminal;
