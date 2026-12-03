/**
 * 「工人模型」页登记（负责单：S22，地址 `#roles`）。外壳合入后自动套上左栏和顶栏。
 * 不变式：没有类型断言（as const 除外）。
 */

import { lazy } from 'react';
import { defineScreen } from '../../define/define';

/** 画面代码的载入函数。登记表（app/registry.ts）用它按需加载，不走 React.lazy 的 Suspense（见 app/lazy-screen.tsx） */
export const loadScreen = () => import('./RolesPage').then((mod) => ({ default: mod.RolesPage }));

export const roles = defineScreen({
  id: 'roles',
  match: (path) => path === 'roles',
  title: '角色与模型',
  examples: ['#roles'],
  component: lazy(loadScreen),
});

export default roles;
