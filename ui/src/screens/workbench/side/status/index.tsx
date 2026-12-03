import React from 'react';
import { lazyPart } from '../../lazy-part';

export interface BlockProps {
  ws: string;
}

/** 窄屏现状块：1024 及以上不挂在页面上，从 extras 统一按需下载（#2558） */
const StatusSidebar = lazyPart<{ ws: string }>(
  () => import('../../extras').then((m) => ({ default: m.StatusSidebar })),
  { placeholder: <div data-screen-loading="" hidden /> },
);

export default function StatusBlock(props: BlockProps): React.JSX.Element {
  return <StatusSidebar ws={props.ws} />;
}
