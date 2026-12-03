import React from 'react';
import { defineCard } from '../../define/define';
import { AskCard } from './AskCard';
import { HeldCard } from './HeldCard';

/**
 * 卡片登记入口：由 cards/registry.ts 收集。
 * <Card kind="ask" ask={…} pane={…} projectName={…} /> 或 <Card kind="ask" dialog={…} … />。
 * 读不出窗格时写空串，卡片仍可显示，发送时由后台拒绝。
 */
function readText(val: unknown): string | undefined {
  return typeof val === 'string' && val.trim() ? val : undefined;
}

function readOrder(val: unknown): number | undefined {
  return typeof val === 'number' && Number.isInteger(val) && val > 0 ? val : undefined;
}

function AskCardEntry(props: { kind: 'ask'; [key: string]: unknown }): React.JSX.Element | null {
  return (
    <AskCard
      ask={props['ask']}
      dialog={props['dialog']}
      pane={readText(props['pane']) ?? ''}
      projectName={readText(props['projectName'])}
      order={readOrder(props['order'])}
      total={readOrder(props['total'])}
      chatHref={readText(props['chatHref'])}
      titleSize={props['titleSize'] === 'title' ? 'title' : props['titleSize'] === 'display' ? 'display' : undefined}
      offline={props['offline'] === true}
    />
  );
}

/** 发件箱里不确定、未送达的话：<Card kind="uncertain" held={…} projectName={…} offline={…} />（未送达同写 kind="undelivered"） */
function HeldCardEntry(props: { kind: string; [key: string]: unknown }): React.JSX.Element | null {
  return (
    <HeldCard
      held={props['held']}
      projectName={readText(props['projectName'])}
      offline={props['offline'] === true}
    />
  );
}

export default defineCard({
  kind: 'ask',
  component: AskCardEntry,
});

/** 同一目录登记的附加种类，由 cards/registry.ts 一并收集 */
export const extraCards = [
  defineCard({ kind: 'uncertain', component: HeldCardEntry }),
  defineCard({ kind: 'undelivered', component: HeldCardEntry }),
];
