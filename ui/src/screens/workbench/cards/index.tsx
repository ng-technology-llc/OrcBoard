/**
 * 工作台「答题卡嵌入与待你回答提醒条」块。
 * 根组件经 import.meta.glob('./** /index.tsx') 挂载本目录。
 * 卡的数据与画法在 `../card-state.tsx`（与对话时间线共用）；插进时间线那部分由工作台根在父层交给对话块。
 * 不变式：除 as const 外没有类型断言；画面不引用别的画面。
 */

import React from 'react';
import { useBoard } from '../../../api/board';
import { WorkbenchCards } from './WorkbenchCards';
import type { BlockProps } from './types';

export default function Block(props: BlockProps): React.JSX.Element | null {
  const { data } = useBoard();
  const project = data?.board?.projects.find((p) => p.id === props.ws) ?? null;
  const lead = project?.lead ?? null;
  if (!project || !lead) return null;

  return <WorkbenchCards ws={props.ws} project={project} />;
}
