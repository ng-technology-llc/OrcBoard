/**
 * 点开以后才用到的部件（菜单、下拉里的内容）按需下载，挪出工作台首屏 chunk（#1438）。
 *
 * 不走 React.lazy + Suspense：Suspense 显示过占位以后，React 会把换上内容推迟到占位出现后 300 毫秒（理由同 app/lazy-screen.tsx）。
 * 这里下载期间什么也不画，到了用一次同步渲染换上，挂载后的副作用（焦点、取数）当场执行。
 * 下载期间画调用方给的占位（不给就什么也不画）；下载失败时同样，下次再渲染时重新下载（收起再点开一次即可）。
 */

import { createElement, useEffect, useReducer, type ComponentType, type ReactElement } from 'react';
import { flushSync } from 'react-dom';

export interface LazyPartOptions {
  /** 下载期间画的东西；不给就什么也不画 */
  placeholder?: ReactElement;
}

/** 按需下载的部件；preload() 提前开始下载（要用之前先下好，点开时不用等） */
export type LazyPart<P> = ComponentType<P> & { preload: () => void };

export function lazyPart<P extends object>(load: () => Promise<{ default: ComponentType<P> }>, options: LazyPartOptions = {}): LazyPart<P> {
  let Loaded: ComponentType<P> | null = null;
  let started: Promise<unknown> | null = null;
  const start = () =>
    (started ??= load().then(
      (mod) => {
        Loaded = mod.default;
      },
      () => {
        started = null;
      },
    ));

  function LazyPart(props: P) {
    const [, rerender] = useReducer((n: number) => n + 1, 0);
    const pending = Loaded === null;
    useEffect(() => {
      if (pending) void start().then(() => flushSync(rerender));
    }, []);
    return Loaded === null ? (options.placeholder ?? null) : createElement(Loaded, props);
  }
  return Object.assign(LazyPart, {
    preload: () => {
      void start();
    },
  });
}
