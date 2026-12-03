/**
 * 首页画面登记（地址 `#`、`#home`、兼容 `#now`）
 *
 * 规范：docs/design/home.md
 * 不变式：除 as const 外禁止一切类型断言。
 */

import { lazy } from 'react';
import { defineScreen } from '../../define/define';

/** 画面代码的载入函数。登记表（app/registry.ts）用它按需加载，不走 React.lazy 的 Suspense（见 app/lazy-screen.tsx） */
export const loadScreen = () => import('./HomeScreen').then((mod) => ({ default: mod.HomeScreen }));

export const homeScreen = defineScreen({
  id: 'home',
  match: (path: string) => {
    const clean = path.replace(/^[#/]+/, '').split('?')[0];
    return clean === '' || clean === 'home' || clean === 'now';
  },
  title: '首页',
  examples: ['#', '#home'],
  component: lazy(loadScreen),
});

export default homeScreen;
