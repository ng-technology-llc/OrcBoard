/**
 * 按需加载的载入方式（#1244 起用于画面按路由懒加载；#1484 起放在 ui 层，画面与外壳都能用）。
 * 外壳里的 app/lazy-screen.tsx 只是转出这里的内容。
 *
 * 为什么不用 `React.lazy` + `Suspense`：`Suspense` 一旦显示过占位，React 会对随后的重试做 300 毫秒节流
 * （react-dom 的 FALLBACK_THROTTLE_MS），节流用的是 setTimeout。假时钟暂停时这段时间不会自己走，
 * 画面就一直出不来（CI 队列「时钟暂停」的几条用例因此在页面出现前超时）。
 * 这里不走 Suspense：占位就是一个盒子，画面到了用一次普通的状态更新换上去，没有节流，也不用定时器。
 *
 * 加载只开始一次，结果记在模块里；失败时在渲染里抛出，由外层的 LoadErrorBoundary 接住（原位出「这一页没加载出来」）。
 * 不变式：没有类型断言（as const 除外）。
 */

import { createElement, useEffect, useReducer, type ComponentType, type ReactNode } from 'react';
import { flushSync } from 'react-dom';

/** 画面还在下载时的占位：主区里一个撑满可用高度的块，外壳与主区位置都不动 */
export function ScreenLoading() {
  return <div data-screen-loading="true" style={{ flex: 1 }} aria-busy="true" />;
}

type Loaded<P> =
  | { status: 'pending' }
  | { status: 'ready'; Component: ComponentType<P> }
  | { status: 'failed'; error: unknown };

export interface LazyOptions {
  /** 下载期间显示什么；画面用默认的占位盒子，叠在画面上的弹层不占位（传 null） */
  placeholder?: ReactNode;
  /** 下载完用同步渲染换上（弹层用） */
  sync?: boolean;
}

/**
 * 返回一个普通的函数组件（登记表与 `ComponentType` 类型照旧）。`load` 是动态 import，
 * 只在第一次渲染时调用，之后同一个组件的所有实例共用这一份结果。
 */
export function lazyScreen<P extends object>(
  load: () => Promise<{ default: ComponentType<P> }>,
  options: LazyOptions = {},
): ComponentType<P> {
  const { placeholder = <ScreenLoading />, sync = false } = options;
  let loaded: Loaded<P> = { status: 'pending' };
  let started: Promise<void> | null = null;

  const start = (): Promise<void> => {
    if (started === null) {
      started = load().then(
        (mod) => {
          loaded = { status: 'ready', Component: mod.default };
        },
        (error: unknown) => {
          loaded = { status: 'failed', error };
        },
      );
    }
    return started;
  };

  function LazyScreen(props: P) {
    const [, rerender] = useReducer((n: number) => n + 1, 0);
    const showedPlaceholder = loaded.status === 'pending';
    // 用这一次渲染看到的状态决定要不要等：即使加载在渲染与提交之间已经完成，也要再渲染一次换成画面
    useEffect(() => {
      if (!showedPlaceholder) return;
      void start().then(() => {
        // 弹层要和「点一下就在」的写法同一个节拍：一次同步渲染，挂载后的副作用（取数、焦点）当场执行，
        // 不拖到下一帧之后（否则点开后到数据开始取之间多出一段空档，用例会撞在这段空档里）
        if (sync) flushSync(rerender);
        else rerender();
      });
    }, []);

    if (loaded.status === 'pending') {
      start();
      return placeholder;
    }
    if (loaded.status === 'failed') throw loaded.error;
    return createElement(loaded.Component, props);
  }

  return LazyScreen;
}
