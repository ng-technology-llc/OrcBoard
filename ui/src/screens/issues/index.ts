/**
 * 工单页的登记：地址 `#issues`，也认 `#issues?p=<工作区>`（工作台的工单链接）和旧地址 `#issues/<工作区>/<进度>`。
 * 不变式：没有类型断言（as const 除外）。
 */

import { lazy } from 'react';
import { defineScreen } from '../../define/define';

/** 画面代码的载入函数。登记表（app/registry.ts）用它按需加载，不走 React.lazy 的 Suspense（见 app/lazy-screen.tsx） */
export const loadScreen = () => import('./IssuesScreen').then((mod) => ({ default: mod.IssuesScreen }));

export const issuesScreen = defineScreen({
  id: 'issues',
  match: (path) => path === 'issues' || path.startsWith('issues/'),
  title: '工单',
  examples: ['#issues', '#issues?p=wA'],
  component: lazy(loadScreen),
});

export default issuesScreen;
