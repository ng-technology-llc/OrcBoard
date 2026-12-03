/**
 * 宽屏页头（#1949，规格见 #1943 计划第 2 节）。
 *
 * ≥1024：`<header data-page-head>` 64 高，不铺底色、不画线、无阴影、不吸顶；里面是页名 h1
 * （`data-page-title="true"`）、可选的一行小结 `sub`、可选的右端 44 圆按钮 `end`。<1024：什么都不画。
 * `data-page-head` 的值：页面自己的实例是 "true"，外壳兜底的 `fallback` 实例是 "fallback"。
 *
 * 「这一页有自己的页头」计数：`useClaimPageHead()` 在调用它的组件挂载期间把计数加一（layout effect，
 * 同 TopBarSlots.tsx 的做法），`usePageHeadOwned()` 读计数是否大于零。非 fallback 的 PageHead 自己会认领；
 * 自己画页头的画面（聊天页、项目页）直接调用 `useClaimPageHead()`。外壳据此决定画不画兜底页头。
 *
 * 不变式：除 as const 外禁止一切类型断言。部件不引用画面。
 */

import { useLayoutEffect, useSyncExternalStore, type JSX, type ReactNode } from 'react';
import { useWidth } from './useWidth';
import './page-head.css';

let claims = 0;
const listeners = new Set<() => void>();

function changed(): void {
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

function owned(): boolean {
  return claims > 0;
}

/** 调用它的组件挂载期间，这一页算「有自己的页头」（计数，不是开关） */
export function useClaimPageHead(): void {
  useLayoutEffect(() => {
    claims += 1;
    changed();
    return () => {
      claims -= 1;
      changed();
    };
  }, []);
}

/** 这一页现在有没有自己的页头（外壳用它决定要不要画兜底页头） */
export function usePageHeadOwned(): boolean {
  return useSyncExternalStore(subscribe, owned, owned);
}

export interface PageHeadProps {
  /** 页名，写进 h1 */
  title: string;
  /** 页名下面一行小结，可以带按钮 */
  sub?: ReactNode;
  /** 右端的 44 圆按钮 */
  end?: ReactNode;
  /** 页名和小结居中（默认）或左对齐 */
  align?: 'center' | 'start';
  /** 原样加在 header 上，页面沿用自己原来的类名 */
  className?: string;
  /** 只给外壳兜底用：照样画页名，但不认领 */
  fallback?: boolean;
}

function PageHeadView({ title, sub, end, align = 'center', className, fallback }: PageHeadProps): JSX.Element | null {
  const { isNarrow } = useWidth();
  if (isNarrow) return null;
  const classes = ['page-head', `page-head--${align}`, className].filter(Boolean).join(' ');
  return (
    <header data-page-head={fallback ? 'fallback' : 'true'} className={classes}>
      <h1 data-page-title="true" className="page-head__title">
        {title}
      </h1>
      {sub ? <div className="page-head__sub">{sub}</div> : null}
      {end ? <div className="page-head__end">{end}</div> : null}
    </header>
  );
}

function ClaimingPageHead(props: PageHeadProps): JSX.Element | null {
  useClaimPageHead();
  return <PageHeadView {...props} />;
}

export function PageHead(props: PageHeadProps): JSX.Element {
  return props.fallback ? <PageHeadView {...props} /> : <ClaimingPageHead {...props} />;
}
