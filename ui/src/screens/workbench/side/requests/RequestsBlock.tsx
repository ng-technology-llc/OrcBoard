import React, { useRef, useState } from 'react';
import { useBoard } from '../../../../api/board';
import { requests, type RequestSegmentItem, type RequestsResult } from '../../../../model/progress';
import { Text } from '../../../../parts/Text';
import { CollapsibleRequestItem, RequestItem, type ItemGroup } from './RequestItem';
import { blockViewOf, setBlockView } from './requests-keep';
import { tallScreen, useWindowValue } from '../use-window-value';
import './requests.css';

/** 进行中展开的最多条数；其余折成一行。高屏（高度不小于 1400）16 条之前是 12 条，这里按原来的 12 / 5 */
export const DOING_LIMIT = 5;
export const DOING_LIMIT_TALL = 12;

type Segments = RequestsResult['segments'];

interface FoldSpec {
  key: Exclude<keyof Segments, 'mine' | 'doing'>;
  heading: string;
  mark: string;
  /** 数量的单位；不写就是「项」 */
  unit?: string;
}

/**
 * 折成一行的段（「其余折起」）：每段一行，写名字和项数。
 * 「待领队确认」（#1509）不在「要你做的」里：已回答、等领队结项的需求折在这一行里，点开才列出（同首页的做法）。
 * 「已完成」写成「你交代的事已完成」：这里数的是你交代给领队的事，不是 GitHub 工单（工单数在「本项目的工单」）。
 */
export const FOLDS: FoldSpec[] = [
  { key: 'stalled', heading: '暂无工人', mark: '▲' },
  { key: 'queued', heading: '排队中', mark: '○' },
  { key: 'confirm', heading: '待领队确认', mark: '○' },
  { key: 'unplanned', heading: '未安排', mark: '○' },
  { key: 'done', heading: '需求已完成', mark: '✓', unit: '件' },
];

/** 按 ws（工作区 id 或名字）找项目；找不到时取第一个 */
function pickProject(board: ReturnType<typeof useBoard>['data'], ws: string) {
  const projects = board?.board?.projects ?? [];
  return projects.find((p) => p.id === ws || p.name === ws) ?? projects[0];
}

function countAll(segments: Segments): number {
  return (
    segments.mine.length +
    segments.doing.length +
    segments.queued.length +
    segments.stalled.length +
    segments.unplanned.length +
    segments.confirm.length +
    segments.done.length
  );
}

export interface RequestsBlockProps {
  ws: string;
}

/** 「工人和需求」面板（#1642）里进行中露出的条数，其余折成「其余 N 项」 */
export const DOING_LIMIT_PANEL = 4;

/**
 * 三块共用的取数和展开状态：同一份 requests(project)，每一项只归一段（见 model/progress.requests）。
 * fixedLimit：面板里的那一份（进行中固定露这么多条）；它的展开状态和右栏分开记（ws 后面加个记号），两边互不带动。
 */
function useRequestsState(ws: string, fixedLimit?: number) {
  const viewKey = fixedLimit ? `${ws}\u0000panel` : ws;
  const { data: board, isDisconnected } = useBoard();
  const project = pickProject(board, ws);
  const result = requests(project);
  const { segments } = result;
  const pane = project?.lead?.pane ?? null;
  const offline = Boolean(isDisconnected);

  // 「其余 N 项」和各段的展开状态放在模块里（requests-keep.ts）：窄于 1280 时整块卸掉再挂回来，还是原来的样子（#1273）
  const view = blockViewOf(viewKey);
  const [doingAll, setDoingAllState] = useState(view.doingAll);
  const [openFolds, setOpenFoldsState] = useState<Record<string, boolean>>(view.openFolds);
  const setDoingAll = (next: boolean) => {
    setBlockView(viewKey, { doingAll: next });
    setDoingAllState(next);
  };
  const toggleFold = (key: string) => {
    const next = { ...openFolds, [key]: !openFolds[key] };
    setBlockView(viewKey, { openFolds: next });
    setOpenFoldsState(next);
  };

  const tall = useWindowValue(tallScreen);
  const limit = fixedLimit ?? (tall ? DOING_LIMIT_TALL : DOING_LIMIT);

  const doingShown = doingAll ? segments.doing : segments.doing.slice(0, limit);
  const doingRest = segments.doing.length - doingShown.length;
  return { result, segments, pane, offline, doingAll, setDoingAll, openFolds, toggleFold, doingShown, doingRest };
}

type State = ReturnType<typeof useRequestsState>;

function renderItems(
  items: RequestSegmentItem[],
  group: ItemGroup,
  statusWord: (item: RequestSegmentItem) => string,
  state: State,
  Item = RequestItem,
) {
  return (
    <ul className="requests__list" data-group={group}>
      {items.map((item) => (
        <Item
          key={item.id}
          item={item}
          group={group}
          statusWord={statusWord(item)}
          pane={state.pane}
          offline={state.offline}
        />
      ))}
    </ul>
  );
}

/**
 * 不折起的部分：待你操作（可选）、进行中。待领队确认不在这里，折在「其余折起」的一行里（#1509）。
 * 现状块里待你操作由「要你做的」列，这里不重复列（withMine 为 false）。
 */
function MainParts({ state, withMine, Item }: { state: State; withMine: boolean; Item?: typeof RequestItem }): React.JSX.Element {
  const { segments, doingShown, doingRest, doingAll, setDoingAll } = state;
  /** 展开或收起后焦点仍在这个按钮上（同一个按钮，文字换成「收起」或「其余 N 项」） */
  const moreRef = useRef<HTMLButtonElement | null>(null);
  return (
    <>
      {withMine && segments.mine.length > 0 ? (
        <div className="requests__section" data-section="mine">
          <h3 className="requests__section-title">
            <span aria-hidden="true">●</span> 待办 {segments.mine.length} 项
          </h3>
          {renderItems(segments.mine, 'mine', () => '待办', state)}
        </div>
      ) : null}

      {segments.doing.length > 0 ? (
        <div className="requests__section" data-section="doing">
          <h3 className="requests__section-title">
            <span aria-hidden="true">✻</span> 进行中 {segments.doing.length} 项
          </h3>
          {renderItems(doingShown, 'doing', (item) => item.doers[0]?.stage ?? '进行中', state, Item)}
          {doingRest > 0 || doingAll ? (
            <button
              type="button"
              className="requests__fold"
              aria-expanded={doingAll}
              ref={moreRef}
              onClick={() => {
                setDoingAll(!doingAll);
                setTimeout(() => moreRef.current?.focus(), 0);
              }}
            >
              <span className="fold-label">{doingAll ? '收起' : `其余 ${doingRest} 项`}</span>{' '}
              <span className="fold-arrow">{doingAll ? '▴' : '▸'}</span>
            </button>
          ) : null}
        </div>
      ) : null}
    </>
  );
}

/** 折成一行的几段：点开才列项 */
function FoldParts({ state, folds = FOLDS }: { state: State; folds?: readonly FoldSpec[] }): React.JSX.Element {
  const { segments, openFolds, toggleFold } = state;
  return (
    <>
      {folds.map((fold) => {
        const items = segments[fold.key];
        if (items.length === 0) return null;
        const isOpen = Boolean(openFolds[fold.key]);
        return (
          <div className="requests__section requests__section--fold" key={fold.key} data-section={fold.key}>
            <button
              type="button"
              className="requests__fold more-row"
              aria-expanded={isOpen}
              onClick={() => toggleFold(fold.key)}
            >
              {/* 要你注意的那一段（暂无工人，琥珀）：字带档色；其余折起行的字是正文色 */}
              <span className={`fold-label${fold.key === 'stalled' ? ' tone-amber' : ''}`}>
                <span aria-hidden="true">{fold.mark}</span> {fold.heading} {items.length} {fold.unit ?? '项'}
              </span>{' '}
              <span className="fold-arrow">{isOpen ? '▾' : '▸'}</span>
            </button>
            {isOpen ? renderItems(items, fold.key === 'done' ? 'done' : 'folded', () => fold.heading, state) : null}
          </div>
        );
      })}
    </>
  );
}

/** 现状块里的「你交代的事」（不折起的部分）：只列进行中；待你操作由「要你做的」列，待领队确认折在其余折起里（#1509） */
export function RequestsMain({ ws }: RequestsBlockProps): React.JSX.Element {
  const state = useRequestsState(ws);
  const total = countAll(state.segments);
  return (
    <section className="requests" data-block="requests" aria-labelledby="requests-title">
      <h2 id="requests-title" className="requests__title">
        需求
      </h2>
      {state.result.error ? (
        <p className="requests__error" role="alert">
          无法读取需求：<Text>{state.result.error}</Text>
        </p>
      ) : null}
      {!state.result.error && total === 0 ? <p className="requests__empty">没有需求</p> : null}
      <MainParts state={state} withMine={false} />
    </section>
  );
}

/**
 * 其余折起里需求的几段：待领队确认、未安排、需求已完成。暂无工人、排队中已并进进度块（#1438），这里不再列。
 */
export function RequestsFolds({ ws }: RequestsBlockProps): React.JSX.Element | null {
  const state = useRequestsState(ws);
  if (state.result.error) return null;
  return (
    <div className="requests requests--folds" data-block="requests-folds">
      {/* FOLDS 的前两段（暂无工人、排队中）已在进度块里列出；第三段起是待领队确认、未安排、需求已完成 */}
      <FoldParts state={state} folds={FOLDS.slice(2)} />
    </div>
  );
}

/**
 * 「工人和需求」面板「需求」段里需求的两截（#1642）。待你操作由「待办」列（YouSection），这里不重复。
 * - `part="doing"`：进行中，露 4 项加「其余 N 项」，每项收成一行，点开才在原位列明细和「跟进」；
 * - `part="folds"`：其余各段折成一行（暂无工人、排队中、待领队确认、未安排、需求已完成），点开才列项。
 * 面板的展开状态和右栏分开记。
 */
export function RequestsPanelPart({ ws, part }: RequestsBlockProps & { part: 'doing' | 'folds' }): React.JSX.Element | null {
  const state = useRequestsState(ws, DOING_LIMIT_PANEL);
  const total = countAll(state.segments);
  if (part === 'folds') {
    if (state.result.error) return null;
    return (
      <div className="requests requests--folds" data-block="requests-folds">
        <FoldParts state={state} />
      </div>
    );
  }
  return (
    <section className="requests" data-block="requests" aria-label="需求">
      {state.result.error ? (
        <p className="requests__error" role="alert">
          无法读取需求：<Text>{state.result.error}</Text>
        </p>
      ) : null}
      {!state.result.error && total === 0 ? <p className="requests__empty">没有需求</p> : null}
      <MainParts state={state} withMine={false} Item={CollapsibleRequestItem} />
    </section>
  );
}

/** 完整的一块（窄于 1280 的「你交代的事」页签）：待你操作、进行中、其余折起（含待领队确认，#1509） */
export function RequestsBlock({ ws }: RequestsBlockProps): React.JSX.Element {
  const state = useRequestsState(ws);
  const total = countAll(state.segments);
  return (
    <section className="requests" data-block="requests" aria-labelledby="requests-title">
      <h2 id="requests-title" className="requests__title">
        需求
      </h2>

      {state.result.error ? (
        <p className="requests__error" role="alert">
          无法读取需求：<Text>{state.result.error}</Text>
        </p>
      ) : null}

      {!state.result.error && total === 0 ? <p className="requests__empty">没有需求</p> : null}

      <MainParts state={state} withMine />
      <FoldParts state={state} />
    </section>
  );
}

export default RequestsBlock;
