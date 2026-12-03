/**
 * 首页存储清理那一行（卡下那组可点的行的最后一行，#1650）
 *
 * 规范：docs/design/resources-panel.md「首页那一行」，验收标准 B-resources-262 ~ 265：
 * - 数字是存储清理快照（GET /api/resources）的 decide_count：待你决定的项数，后端只算一次，页面不自己数（#2026）。
 *   可直接清理的项由看板自己清，不算进这一行。
 * - 没有待你决定的项、或未达门槛（少于 5 项工单且最早一项列出未满 6 小时，按快照的 ready）时不展示。
 * - 达到门槛时展示一行「待你决定 N 项 ›」，第二行「最早的一项已列出 X 小时」。
 * - 整行可点，点了打开存储清理对话框（#resources）。
 * 快照在首页打开时读一次，之后看板回包里的 resources_decide（同一个数）变了才重读，不定时轮询。读不到时不展示。
 * 不变式：除 as const 外禁止一切类型断言。
 */

import React, { useEffect, useState } from 'react';
import { getJSON } from '../../api/client';
import type { HomeBoardInput } from './home-types';

export interface IdleResourcesBannerProps {
  /** 看板回包：首页有数据了才读快照 */
  board: HomeBoardInput | null | undefined;
  onOpenResources?: () => void;
}

interface Snapshot {
  decide: number;
  issues: number | null;
  earliest: number | null;
}

function isRecord(v: unknown): v is Record<string, unknown> {
  return typeof v === 'object' && v !== null && !Array.isArray(v);
}

function numOrNull(v: unknown): number | null {
  return typeof v === 'number' && Number.isFinite(v) ? v : null;
}

/** 快照里首页要的三个数；不是快照的形状时为 null */
export function snapshotOf(raw: unknown): Snapshot | null {
  if (!isRecord(raw)) return null;
  const ready = isRecord(raw.ready) ? raw.ready : {};
  return {
    decide: numOrNull(raw.decide_count) ?? 0,
    issues: numOrNull(ready.issues),
    earliest: numOrNull(ready.earliest),
  };
}

/** 看板回包里的 resources_decide：只用来判断要不要重读快照，显示的数照快照的 decide_count */
function decideKey(board: unknown): string {
  if (!isRecord(board)) return '';
  const v = board.resources_decide;
  return typeof v === 'number' ? String(v) : 'null';
}

function useSnapshot(active: boolean, key: string): Snapshot | null {
  const [snap, setSnap] = useState<Snapshot | null>(null);
  useEffect(() => {
    if (!active) return;
    let alive = true;
    getJSON<unknown>('/api/resources')
      .then((raw) => {
        if (alive) setSnap(snapshotOf(raw));
      })
      .catch(() => {
        if (alive) setSnap(null);
      });
    return () => {
      alive = false;
    };
  }, [active, key]);
  return snap;
}

export function IdleResourcesBanner({
  board,
  onOpenResources,
}: IdleResourcesBannerProps): React.JSX.Element | null {
  const snap = useSnapshot(Boolean(board), decideKey(board));
  if (!board || !snap) return null;

  const items = snap.decide;
  if (items <= 0) return null;

  const issues = snap.issues ?? items;
  const earliestVal = snap.earliest;

  // earliest 是绝对时间戳（秒）时取差值；小数值（例如 25200）当持续秒数
  let ageSeconds = 0;
  if (earliestVal !== null) {
    ageSeconds = earliestVal > 1_000_000_000 ? Math.max(0, Math.floor(Date.now() / 1000 - earliestVal)) : Math.max(0, Math.floor(earliestVal));
  }

  const overAge = earliestVal !== null && ageSeconds >= 6 * 3600;
  const overIssues = issues >= 5;
  if (!overAge && !overIssues) return null;

  let ageText = '';
  if (earliestVal !== null && ageSeconds > 0) {
    const hours = Math.floor(ageSeconds / 3600);
    if (hours > 0) {
      ageText = `最早的一项已列出 ${hours} 小时`;
    } else {
      const mins = Math.floor(ageSeconds / 60);
      ageText = mins > 0 ? `最早的一项已列出 ${mins} 分钟` : '最早的一项已列出不足 1 分钟';
    }
  }

  const handleClick = (e: React.MouseEvent) => {
    e.preventDefault();
    if (onOpenResources) {
      onOpenResources();
    } else {
      window.location.hash = '#resources';
    }
  };

  const label = `待你决定 ${items} 项`;
  return (
    <li className="home-row" data-home-row="resources">
      <button
        type="button"
        className="group-row home-row__btn home-res-line"
        data-testid="idle-resources-banner"
        data-open-resources="1"
        aria-label={ageText ? `存储清理：${label}，${ageText}` : `存储清理：${label}`}
        onClick={handleClick}
      >
        <span className="group-row__main">
          <span className="home-row__label">{`存储清理 · ${label}`}</span>
          {ageText ? <span className="group-row__sub">{ageText}</span> : null}
        </span>
        <span className="home-row__arrow home-row__arrow--go" aria-hidden="true">›</span>
      </button>
    </li>
  );
}

export default IdleResourcesBanner;
