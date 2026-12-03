import React, { useId, useState } from 'react';
import type { RequestSegmentItem } from '../../../../model/progress';
import { getStatusDescriptor } from '../../../../model/status';
import { Text } from '../../../../parts/Text';
import { FollowUp } from './FollowUp';

export type ItemGroup = 'mine' | 'doing' | 'folded' | 'done';

function titleOf(item: RequestSegmentItem): string {
  const t = item.title.trim();
  return t ? t : '（没有标题）';
}

export interface RequestItemProps {
  item: RequestSegmentItem;
  group: ItemGroup;
  statusWord: string;
  pane: string | null;
  offline: boolean;
}

/** 一项的明细：现状、原话或领队的话、工单，末尾是「跟进」（已完成的不跟进） */
function RequestDetail({ item, group, pane, offline }: Omit<RequestItemProps, 'statusWord'>): React.JSX.Element {
  const now = item.now || item.why || '';
  const said = item.r?.said ?? '';
  const lines = item.steps.map((s) => `#${s.n} ${s.title || '（没有标题）'} · ${s.stage}`);
  const saidLabel = group === 'mine' ? '领队交代' : '你的原话';
  return (
    <>
      {now ? (
        <p className="requests__item-now">
          <Text>{now}</Text>
        </p>
      ) : null}
      {said ? (
        <p className="requests__item-said">
          {saidLabel}：<Text>{said}</Text>
        </p>
      ) : null}
      {lines.length > 0 ? (
        <ul className="requests__item-steps">
          {lines.map((line) => (
            <li key={line}>
              <Text>{line}</Text>
            </li>
          ))}
        </ul>
      ) : null}
      {group !== 'done' ? (
        <FollowUp itemId={item.id} itemTitle={titleOf(item)} pane={pane} offline={offline} />
      ) : null}
    </>
  );
}

/** 你交代的事的一项：标题、现状、原话或领队的话、工单，末尾是「跟进」 */
export function RequestItem(props: RequestItemProps): React.JSX.Element {
  return (
    <li className={`requests__item requests__item--${props.group}`} data-request-id={props.item.id}>
      <div className="requests__item-head">
        {/* 状态词按「状态五档」取档（同一个词同一档），右栏里带颜色（#1494） */}
        <span className={`requests__status tone-${getStatusDescriptor(props.statusWord).tone}`}>{props.statusWord}</span>
        <span className="requests__item-title">
          <Text>{titleOf(props.item)}</Text>
        </span>
      </div>
      <RequestDetail {...props} />
    </li>
  );
}

/**
 * 收成一行的一项（「工人和需求」面板，#1642）：只露状态词和标题，整行是按钮，点开才在原位列明细和「跟进」。
 * 只有面板用，不进工作台首屏（#1298 的余量）。
 */
export function CollapsibleRequestItem(props: RequestItemProps): React.JSX.Element {
  const [open, setOpen] = useState(false);
  const detailId = useId();
  return (
    <li className={`requests__item requests__item--${props.group}`} data-request-id={props.item.id} data-collapsible>
      <button
        type="button"
        className="requests__item-head requests__item-toggle"
        aria-expanded={open}
        aria-controls={open ? detailId : undefined}
        onClick={(e) => {
          // Safari 点按钮不给焦点：自己放上去，展开后焦点仍在这一行
          e.currentTarget.focus();
          setOpen((v) => !v);
        }}
      >
        <span className={`requests__status tone-${getStatusDescriptor(props.statusWord).tone}`}>{props.statusWord}</span>
        <span className="requests__item-title">
          <Text>{titleOf(props.item)}</Text>
        </span>
        <span className="fold-arrow" aria-hidden="true">
          {open ? '▾' : '▸'}
        </span>
      </button>
      {open ? (
        <div className="requests__item-detail" id={detailId}>
          <RequestDetail {...props} />
        </div>
      ) : null}
    </li>
  );
}

export default RequestItem;
