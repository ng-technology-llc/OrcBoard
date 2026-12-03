/**
 * 项目页登记：地址 `#<ws>`、`#<ws>/<行>`（见 route.ts）。
 * 各块由 Project.tsx 用 import.meta.glob 挂载，本文件只做画面登记。
 * 不变式：没有类型断言（as const 除外）。
 */

import { lazy } from 'react';
import { defineScreen, type ScreenMatchResult } from '../../define/define';
import { parseProjectPath } from './route';

export function matchProject(path: string): ScreenMatchResult | false {
  const route = parseProjectPath(path);
  if (!route) return false;
  return {
    matched: true,
    params: route.row ? { ws: route.ws, row: route.row } : { ws: route.ws },
  };
}

/** 画面代码的载入函数。登记表（app/registry.ts）用它按需加载，不走 React.lazy 的 Suspense（见 app/lazy-screen.tsx） */
export const loadScreen = () => import('./Project').then((mod) => ({ default: mod.ProjectScreen }));

export const projectScreen = defineScreen({
  id: 'project',
  match: matchProject,
  title: (params?: Record<string, string>) => `项目 · ${params?.ws ?? ''}`,
  examples: ['#w1', '#w1/601'],
  component: lazy(loadScreen),
});

export default projectScreen;
