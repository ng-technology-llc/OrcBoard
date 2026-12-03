import React from 'react';
import { defineCard } from '../../define/define';
import { ActionCard, type ActionCardProps } from './ActionCard';

/**
 * 卡片登记入口：由 cards/registry.ts 收集。
 * 数据从 <Card kind="action" ... /> 的属性读出；读不出标题时写「没有标题」。
 */
function isVoidFn(val: unknown): val is () => void {
  return typeof val === 'function';
}

function readText(val: unknown): string | undefined {
  return typeof val === 'string' && val.trim() ? val : undefined;
}

function readStamp(val: unknown): string | null | undefined {
  if (val === null) return null;
  return typeof val === 'string' && val.trim() ? val : undefined;
}

/** 第几项、共几项：两个都得是正整数，否则不写（不编造位置） */
function readPosition(val: unknown): { index: number; total: number } | undefined {
  if (typeof val !== 'object' || val === null) return undefined;
  const index = Reflect.get(val, 'index');
  const total = Reflect.get(val, 'total');
  if (typeof index !== 'number' || typeof total !== 'number') return undefined;
  if (!Number.isInteger(index) || !Number.isInteger(total) || index < 1 || total < index) return undefined;
  return { index, total };
}

function readActionProps(props: Record<string, unknown>): ActionCardProps {
  return {
    title: readText(props['title']) ?? '（没有标题）',
    project: readText(props['project']),
    since: readStamp(props['since']),
    now: readText(props['now']),
    next: readText(props['next']),
    position: readPosition(props['position']),
    handledAt: readStamp(props['handledAt']),
    offline: props['offline'] === true,
    onHandled: isVoidFn(props['onHandled']) ? props['onHandled'] : undefined,
    onUndo: isVoidFn(props['onUndo']) ? props['onUndo'] : undefined,
    onView: isVoidFn(props['onView']) ? props['onView'] : undefined,
  };
}

function ActionCardEntry(props: { kind: 'action'; [key: string]: unknown }): React.JSX.Element {
  return <ActionCard {...readActionProps(props)} />;
}

export default defineCard({
  kind: 'action',
  component: ActionCardEntry,
});
