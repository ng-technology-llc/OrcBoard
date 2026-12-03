/**
 * 首页「进行中」展开后的末段：待开始、未分配、待领队确认、有人处理的异常各自折起的一行（#1650，样稿 A）
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import React from 'react';
import { clock } from '../../model/time';
import { Text } from '../../parts/Text';
import { MoreToggle } from './HomeProgress';
import type {
  HomeNextItem,
  HomeStalledItem,
  HomeConfirmItem,
  HomeHandlingItem,
} from './home-types';

export interface HomeNextSectionProps {
  nextItems: HomeNextItem[];
  doingCount: number;
  folds: {
    stalled: HomeStalledItem[];
    confirm: HomeConfirmItem[];
    handling: HomeHandlingItem[];
  };
  expandedSections: Record<string, boolean>;
  onToggleFold: (key: string) => void;
  isTall?: boolean;
}

/** 有没有要放进「进行中」末段的东西 */
export function hasNextSection(
  nextCount: number,
  doingCount: number,
  folds: HomeNextSectionProps['folds'],
): boolean {
  return nextCount > 0 || doingCount > 0 || folds.stalled.length > 0 || folds.confirm.length > 0 || folds.handling.length > 0;
}

/** 折起的一行（清单的「段」）：整行可点，段名 17 加粗，行尾 ▸／▾；点开在原处展开，焦点留在这一行 */
export function HomeFoldSec({
  foldKey,
  mark,
  markClass,
  title,
  open,
  onToggle,
  block,
  children,
}: {
  foldKey: string;
  mark: string;
  markClass: string;
  title: string;
  open: boolean;
  onToggle: (key: string) => void;
  block?: string;
  children: React.ReactNode;
}): React.JSX.Element {
  return (
    <div className="home-fold-sec" data-home-block={block}>
      <button
        type="button"
        className="home-fold-toggle"
        aria-expanded={open}
        onClick={() => onToggle(foldKey)}
      >
        <span className={`home-mark ${markClass}`}>{mark}</span>
        <span className="home-fold-title">{title}</span>
        <span className="home-fold-arrow" aria-hidden="true">{open ? '▾' : '▸'}</span>
      </button>
      {open ? <ul className="home-fold-content">{children}</ul> : null}
    </div>
  );
}

export function HomeNextSection({
  nextItems,
  doingCount,
  folds,
  expandedSections,
  onToggleFold,
  isTall = false,
}: HomeNextSectionProps): React.JSX.Element | null {
  const nextLimit = isTall ? 8 : 4;
  const isNextAll = Boolean(expandedSections['next']);
  const visibleNext = isNextAll ? nextItems : nextItems.slice(0, nextLimit);

  if (!hasNextSection(nextItems.length, doingCount, folds)) return null;

  return (
    <div className="home-folds" data-home-block="folds">
      {nextItems.length > 0 ? (
        <HomeFoldSec
          foldKey="fold-next"
          block="next"
          mark="○"
          markClass="home-mark--gray"
          title={`待开始 ${nextItems.length} 项`}
          open={Boolean(expandedSections['fold-next'])}
          onToggle={onToggleFold}
        >
          {visibleNext.map((it) => (
            <li key={it.key} className="home-item">
              <Text as="span" className="home-item__title">{it.text}</Text>
              <span className="home-item__sub">
                <Text as="span">{it.ofTitle}</Text>
                <Text as="span"> · {it.projectName}</Text>
              </span>
            </li>
          ))}
          {nextItems.length > nextLimit ? (
            <MoreToggle
              open={isNextAll}
              restText={`其余 ${nextItems.length - nextLimit} 项`}
              onToggle={() => onToggleFold('next')}
            />
          ) : null}
        </HomeFoldSec>
      ) : doingCount > 0 ? (
        <p className="home-sec__empty" data-home-block="next">领队没有写下一步</p>
      ) : null}

      {folds.stalled.length > 0 ? (
        <HomeFoldSec
          foldKey="fold-stalled"
          mark="▲"
          markClass="home-mark--amber"
          title={`未分配 ${folds.stalled.length} 项`}
          open={Boolean(expandedSections['fold-stalled'])}
          onToggle={onToggleFold}
        >
          {folds.stalled.map((st) => (
            <li key={st.key} className="home-item">
              <Text as="span" className="home-item__title">{st.title}</Text>
              <span className="home-item__sub">
                {st.why ? <Text as="span">{st.why} · </Text> : null}
                <Text as="span">{st.projectName}</Text>
              </span>
            </li>
          ))}
        </HomeFoldSec>
      ) : null}

      {folds.confirm.length > 0 ? (
        <HomeFoldSec
          foldKey="fold-confirm"
          mark="○"
          markClass="home-mark--gray"
          title={`待领队确认 ${folds.confirm.length} 项`}
          open={Boolean(expandedSections['fold-confirm'])}
          onToggle={onToggleFold}
        >
          {folds.confirm.map((cf) => (
            <li key={cf.key} className="home-item">
              <Text as="span" className="home-item__title">{cf.title}</Text>
              <span className="home-item__sub">
                {cf.now ? <Text as="span">{cf.now} · </Text> : null}
                <Text as="span">{cf.projectName}</Text>
              </span>
            </li>
          ))}
        </HomeFoldSec>
      ) : null}

      {folds.handling.length > 0 ? (
        <HomeFoldSec
          foldKey="fold-handling"
          mark="○"
          markClass="home-mark--gray"
          title={`有人处理的异常 ${folds.handling.length} 处`}
          open={Boolean(expandedSections['fold-handling'])}
          onToggle={onToggleFold}
        >
          {folds.handling.map((h) => (
            <li key={h.key} className="home-item">
              <Text as="span" className="home-item__title">{h.text}</Text>
              <span className="home-item__sub">
                <Text as="span">{h.projectName} · {h.by}</Text>
                {h.notifiedAt ? <span> · {clock(h.notifiedAt)}</span> : null}
              </span>
            </li>
          ))}
        </HomeFoldSec>
      ) : null}
    </div>
  );
}
