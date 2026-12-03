/**
 * 待你决定画面登记（负责单：S27a、S27b，地址 `#inbox`）。
 * 不变式：没有类型断言（as const 除外）。
 */

import { lazy } from 'react';
import { defineScreen } from '../../define/define';

/** 画面代码的载入函数。登记表（app/registry.ts）用它按需加载，不走 React.lazy 的 Suspense（见 app/lazy-screen.tsx） */
export const loadScreen = () => import('./InboxScreen').then((mod) => ({ default: mod.InboxScreen }));

export const inboxScreen = defineScreen({
  id: 'inbox',
  match: (path) => path === 'inbox' || path.startsWith('inbox/'),
  title: '待你决定',
  examples: ['#inbox', '#inbox/item-1'],
  component: lazy(loadScreen),
});

export default inboxScreen;
