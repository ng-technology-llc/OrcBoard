import React from 'react';
import { useWindowValue } from '../use-window-value';
import { RequestsBlock } from './RequestsBlock';

export interface BlockProps {
  ws: string;
}

/** 窄于 1280：「你交代的事」是底部切换的一个页签，整块在这里挂；宽屏它已并进右栏现状块（StatusSidebar），这里不挂，免得同一批事出现两次 */
function isNarrow(): boolean {
  if (typeof window === 'undefined') return false;
  return window.innerWidth < 1280;
}

/**
 * 工作台「你交代的事（点了就发）」块。工作台根用 import.meta.glob 挂载本目录的 index.tsx，
 * 默认导出即块本身。窄于 1280 才显示（见 isNarrow）；宽屏的同一批事由现状块的 RequestsMain/RequestsFolds 列。
 */
export default function RequestsBlockEntry(props: BlockProps): React.JSX.Element | null {
  const narrow = useWindowValue(isNarrow);
  if (!narrow) return null;
  return <RequestsBlock ws={props.ws} />;
}

export { RequestsBlock };
