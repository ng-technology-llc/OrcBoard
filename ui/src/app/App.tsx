/**
 * OrcBoard 应用主入口组件
 *
 * 规范：挂上 Providers、RouterProvider 与 Shell 外壳。
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import { useEffect, useMemo } from 'react';
import { Providers } from './providers';
import { RouterProvider } from './router';
import { Shell } from './Shell';
import { initTheme } from './theme';
import { usePresenceBeat } from './presence';
import { useBoard } from '../api/board';
import { useBoardEvents } from '../api/events';
import { countsOf } from '../model/counts';

function BoardEventsSync() {
  useBoardEvents();
  return null;
}

/** 前台心跳：真人在前台用着看板时向后台报，后台据此判断要不要推送（#2557） */
function PresenceSync() {
  usePresenceBeat();
  return null;
}

/**
 * 标签页标题：写「(N) OrcBoard」，待你回答数写在最前面，与左栏、导航同一个数
 * （B-overview-017、B-part-counts-016；写法见 docs/design/shell.md「去掉的」一节）。
 */
function DocumentTitleSync() {
  const { data: board } = useBoard();
  const asking = useMemo(() => countsOf(board).asking, [board]);

  useEffect(() => {
    const base = 'OrcBoard';
    document.title = asking > 0 ? `(${asking}) ${base}` : base;
  }, [asking]);

  return null;
}

export function App() {
  useEffect(() => {
    initTheme();
  }, []);

  return (
    <Providers>
      <BoardEventsSync />
      <PresenceSync />
      <RouterProvider>
        <DocumentTitleSync />
        <Shell />
      </RouterProvider>
    </Providers>
  );
}

export default App;
