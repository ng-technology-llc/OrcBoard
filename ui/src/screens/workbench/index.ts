import { lazy } from 'react';
import { defineScreen } from '../../define/define';

/** 画面代码的载入函数。登记表（app/registry.ts）用它按需加载，不走 React.lazy 的 Suspense（见 app/lazy-screen.tsx） */
export const loadScreen = () => import('./Workbench').then((mod) => ({ default: mod.Workbench }));

export default defineScreen({
  id: 'workbench',
  match: (path: string) => {
    const clean = path.replace(/^[#/]+/, '');
    return clean === 'workbench' || clean.startsWith('leads/');
  },
  title: '工作台',
  examples: ['#/workbench'],
  component: lazy(loadScreen),
});
