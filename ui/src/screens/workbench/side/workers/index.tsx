import React from 'react';
import { lazyPart } from '../../lazy-part';

export interface BlockProps {
  ws: string;
}

/** 窄屏工人块：1024 及以上不挂在页面上，从 extras 统一按需下载（#2558） */
const WorkersBlock = lazyPart<{ ws: string }>(
  () => import('../../extras').then((m) => ({ default: m.WorkersBlock })),
  { placeholder: <div data-screen-loading="" hidden /> },
);

/**
 * 工作台「工人」块。工作台根用 import.meta.glob 挂载本目录的 index.tsx，默认导出即块本身。
 */
export default function Block(props: BlockProps): React.JSX.Element {
  return <WorkersBlock ws={props.ws} />;
}
