/**
 * CI 队列画面的登记（地址 `#ci`）。外壳已有左栏与「更多」入口，这里只登记画面本身。
 * 不变式：没有类型断言（as const 除外）。
 */

import { lazy } from 'react';
import { defineScreen } from '../../define/define';

/** 画面代码的载入函数。登记表（app/registry.ts）用它按需加载，不走 React.lazy 的 Suspense（见 app/lazy-screen.tsx） */
export const loadScreen = () => import('./CiScreen').then((mod) => ({ default: mod.CiScreen }));

export const ciScreen = defineScreen({
  id: 'ci',
  match: (path) => path === 'ci',
  title: 'CI 队列',
  examples: ['#ci'],
  component: lazy(loadScreen),
});

export default ciScreen;
