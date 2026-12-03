/**
 * 领队列表页的登记（#leads）
 *
 * 只精确匹配 `#leads`；`#leads/<项目>` 由 app/router.tsx 的旧地址规则解析成工作台。
 */

import { lazy } from 'react';
import { defineScreen } from '../../define/define';

/** 画面代码的载入函数。登记表（app/registry.ts）用它按需加载，不走 React.lazy 的 Suspense（见 app/lazy-screen.tsx） */
export const loadScreen = () => import('./LeadsScreen').then((mod) => ({ default: mod.LeadsScreen }));

export const leads = defineScreen({
  id: 'leads',
  match: (path) => path === 'leads',
  title: '领队',
  examples: ['#leads'],
  component: lazy(loadScreen),
});

export default leads;
