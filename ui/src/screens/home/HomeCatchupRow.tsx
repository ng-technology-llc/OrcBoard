/**
 * 首页简报块单行渲染与链接/详情规则（#2270）
 *
 * 规范：docs/design/home.md「简报块」一节。
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import React from 'react';
import type { CatchupItem } from '../../api/gen/endpoints/catchup';
import { clock } from '../../model/time';
import { Text } from '../../parts/Text';
import type { HomeBoardInput } from './home-types';
import { extractProjects, getProjectName, homePlain } from './home-utils';

const PROBLEM_BLOCKERS = new Set(['卡住了，等领队处理', '主干检查未通过，等修好再合入']);

const SECTION_LABELS: Record<CatchupItem['section'], string> = {
  wait: '● 待你决定',
  doing: '✻ 进行中',
  done: '✓ 已完成',
};

const STEP_NAMES: Record<number, string> = {
  1: '定方案',
  2: '写代码',
  3: '审查合入',
  4: '装上去核对',
};

/** 与后端 domain/catchup.py _is_problem 一致 */
export function isProblemItem(item: CatchupItem): boolean {
  return Boolean(item.problem) || PROBLEM_BLOCKERS.has(item.blocker);
}

/** 从看板提取各项目对应的需求行 ID 集合，用于识别 wait 项是否对应 req:<id> */
export function buildProjectRequestIds(board: HomeBoardInput | null | undefined): Map<string, Set<string>> {
  const map = new Map<string, Set<string>>();
  for (const proj of extractProjects(board)) {
    const rows = proj.requests?.rows;
    if (!Array.isArray(rows) || rows.length === 0) continue;
    const ids = new Set<string>();
    for (const row of rows) {
      if (row && typeof row.id === 'string' && row.id.trim()) {
        ids.add(row.id.trim());
      }
    }
    if (ids.size === 0) continue;
    for (const key of [getProjectName(proj), proj.id?.trim() ?? '']) {
      if (key && !map.has(key)) map.set(key, ids);
    }
  }
  return map;
}

function extractKeyIdent(item: CatchupItem): string {
  const lastColon = item.key.lastIndexOf(':');
  if (lastColon <= 0) return '';
  const head = item.key.slice(0, lastColon);
  const prefix = `${item.project}:`;
  if (head.startsWith(prefix)) return head.slice(prefix.length);
  const firstColon = head.indexOf(':');
  return firstColon >= 0 ? head.slice(firstColon + 1) : '';
}

/**
 * 计算简报一行的去向（#2270）：
 * - 断线时返回 null（整行不可点）
 * - 待你决定：能从 key 认出 req / held / operate 的进 #inbox/<卡键>，其余（题目、终端选择）进 #inbox
 * - 进行中 / 已完成：按分栏宽度规则进该项目聊天页（<1024 #leads/<id>，≥1024 #workbench?ws=<id>）
 */
export function catchupItemHref(
  item: CatchupItem,
  offline: boolean,
  isNarrow: boolean,
  projectIds: ReadonlyMap<string, string>,
  projectReqIds: ReadonlyMap<string, ReadonlySet<string>>,
): string | null {
  if (offline) return null;
  if (item.section === 'wait') {
    const ident = extractKeyIdent(item);
    if (ident.startsWith('held:') || ident.startsWith('req:')) {
      return `#inbox/${encodeURIComponent(ident)}`;
    }
    if (ident === 'operate') {
      const id = projectIds.get(item.project);
      return id ? `#inbox/${encodeURIComponent(`operate:${id}`)}` : '#inbox';
    }
    if (ident.startsWith('dialog:') || ident.startsWith('held-ans:')) {
      return '#inbox';
    }
    if (/^R\d+$/.test(ident) || projectReqIds.get(item.project)?.has(ident)) {
      return `#inbox/${encodeURIComponent(`req:${ident}`)}`;
    }
    return '#inbox';
  }
  const id = projectIds.get(item.project);
  if (!id) return null;
  return isNarrow ? `#leads/${encodeURIComponent(id)}` : `#workbench?ws=${encodeURIComponent(id)}`;
}

function sentence(text: string): string {
  const s = text.trim();
  if (!s) return '';
  return /[。？！]$/.test(s) ? s : `${s}。`;
}

function waitTailText(item: CatchupItem, nowMs: number): string {
  if (!item.waiting_since) return '刚提出'; // copy-ok: #2270 照排版示范写法
  const sinceMs = Date.parse(item.waiting_since);
  if (!Number.isFinite(sinceMs)) return '刚提出'; // copy-ok: #2270 照排版示范写法
  const hours = Math.floor(Math.max(0, nowMs - sinceMs) / 3_600_000);
  return hours >= 1 ? `已等 ${hours} 小时` : '刚提出'; // copy-ok: #2270 照排版示范写法
}

function doneTailText(item: CatchupItem, nowMs: number): string {
  const fromEnded = clock(item.ended_at, nowMs);
  if (fromEnded) return `完成于 ${fromEnded}`;
  const m = /已完成[（(]((?:\d\d-\d\d |(?:\d{4}年)?\d{1,2}月\d{1,2}日 )?\d\d:\d\d)[）)]/.exec(item.blocker);
  return m?.[1] ? `完成于 ${m[1]}` : '';
}

type ParsedAdvice = { kind: 'split'; main: string; why: string } | { kind: 'plain'; main: string };

function splitAdvice(raw: string): ParsedAdvice {
  const cleaned = homePlain(raw);
  const splitMatch = /^建议[：:]\s*(.+)（([^（）]+)）[。.]?$/.exec(cleaned);
  if (splitMatch && splitMatch[1] && splitMatch[2]) {
    return { kind: 'split', main: splitMatch[1].trim(), why: splitMatch[2].trim() };
  }
  const prefixMatch = /^建议[：:]\s*(.+)$/.exec(cleaned);
  if (prefixMatch && prefixMatch[1]) {
    return { kind: 'plain', main: prefixMatch[1].trim() };
  }
  return { kind: 'plain', main: cleaned };
}

function waitFallbackDetail(item: CatchupItem): string {
  const blocker = homePlain(item.blocker);
  if (item.key.includes(':dialog:')) return '终端等待你选择。';
  if (item.key.includes(':operate:') || blocker.startsWith('待你操作：')) return '需要你操作。';
  if (item.key.includes(':held:') || item.key.includes(':held-ans:')) return sentence(blocker);
  if (blocker.startsWith('卡在「') && blocker.endsWith('」')) {
    return sentence(`现状：${blocker.slice(3, -1)}`);
  }
  return sentence(blocker);
}

function doingZeroText(blocker: string): string {
  if (!blocker || blocker === '未安排') return '还没开始'; // copy-ok: #2270 照后端 _doing_detail 写法
  if (blocker.startsWith('已转给 ') && blocker.endsWith('，未接手')) {
    return `${blocker.slice(0, -'，未接手'.length)}，对方还没接手`; // copy-ok: #2270 照后端 _doing_detail 写法
  }
  return blocker;
}

function renderWaitDetail(item: CatchupItem, tailEl: React.JSX.Element | null): React.JSX.Element | null {
  const rawAdvice = typeof item.advice === 'string' ? item.advice.trim() : '';
  if (rawAdvice) {
    const parsed = splitAdvice(rawAdvice);
    return (
      <div className="home-catchup__detail">
        <span className="home-catchup__k">建议</span>
        <Text as="span" className="home-catchup__advice-main">{parsed.main}</Text>
        {parsed.kind === 'split' ? (
          <Text as="span" className="home-catchup__advice-why">{parsed.why}</Text>
        ) : null}
        {tailEl}
      </div>
    );
  }
  const detail = waitFallbackDetail(item);
  if (!detail && !tailEl) return null;
  return (
    <div className="home-catchup__detail">
      {detail ? <Text as="span" className="home-catchup__advice-main">{detail}</Text> : null}
      {tailEl}
    </div>
  );
}

function renderDoingDetail(item: CatchupItem, tailEl: React.JSX.Element | null, stacked: boolean): React.JSX.Element {
  const step = Math.max(0, Math.min(4, Math.floor(item.step || 0)));
  const blocker = homePlain(item.blocker);
  const eta = homePlain(item.eta);
  const problem = isProblemItem(item);
  const detailCls = `home-catchup__detail${stacked ? ' home-catchup__detail--stacked' : ''}`;
  const inlineLabel = stacked ? (
    <>
      <span className="home-catchup__label home-catchup__label--doing home-catchup__label--inline">
        {SECTION_LABELS.doing}
      </span>
      {' · '}
    </>
  ) : null;

  if (step >= 1) {
    const stepName = STEP_NAMES[step] ?? '';
    const stuckText = problem ? (eta && blocker ? `${blocker}；${eta}` : blocker || eta) : '';
    const nextText = !problem ? eta || blocker : '';
    return (
      <div className={detailCls}>
        {inlineLabel}
        <span
          className={`home-catchup__bar${problem ? ' home-catchup__bar--problem' : ''}`}
          role="progressbar"
          aria-valuenow={step}
          aria-valuemin={0}
          aria-valuemax={4}
          aria-label={`第 ${step}/4 步`}
        >
          {[1, 2, 3, 4].map((n) => (
            <span
              key={n}
              className={`home-catchup__bar-cell${n <= step ? ' home-catchup__bar-cell--on' : ''}`}
            />
          ))}
        </span>
        {stepName ? <span className="home-catchup__step-name">{stepName}</span> : null}
        {problem ? (
          stuckText ? (
            <>
              {stacked ? ' · ' : null}
              <Text as="span" className="home-catchup__stuck">{stuckText}</Text>
            </>
          ) : null
        ) : nextText ? (
          <>
            {stacked ? ' · ' : null}
            <span className="home-catchup__k home-catchup__k--step">下一步</span>
            <Text as="span" className="home-catchup__next">{nextText}</Text>
          </>
        ) : null}
        {tailEl}
      </div>
    );
  }

  const zeroText = doingZeroText(blocker);
  return (
    <div className={detailCls}>
      {inlineLabel}
      <Text as="span" className="home-catchup__zero">{zeroText}</Text>
      {problem && eta ? <Text as="span" className="home-catchup__stuck">{`；${eta}`}</Text> : null}
      {!problem && eta ? (
        <>
          {stacked ? ' · ' : null}
          <span className="home-catchup__k home-catchup__k--step">下一步</span>
          <Text as="span" className="home-catchup__next">{eta}</Text>
        </>
      ) : null}
      {tailEl}
    </div>
  );
}

function renderDoneDetail(tailEl: React.JSX.Element | null): React.JSX.Element {
  return (
    <div className="home-catchup__detail home-catchup__detail--stacked">
      <span className="home-catchup__label home-catchup__label--done home-catchup__label--inline">
        {SECTION_LABELS.done}
      </span>
      {tailEl ? (
        <>
          {' · '}
          {tailEl}
        </>
      ) : null}
    </div>
  );
}

export interface HomeCatchupRowProps {
  item: CatchupItem;
  href: string | null;
  compact: boolean;
  isNarrow: boolean;
}

export function HomeCatchupRow({ item, href, compact, isNarrow }: HomeCatchupRowProps): React.JSX.Element {
  const nowMs = Date.now();
  const title = homePlain(item.title);
  const tailText =
    item.section === 'wait'
      ? waitTailText(item, nowMs)
      : item.section === 'done'
        ? doneTailText(item, nowMs)
        : '';
  const tailEl = tailText ? <span className="home-catchup__meta">{tailText}</span> : null;

  const stacked = isNarrow && (item.section === 'doing' || item.section === 'done');
  const hasDetail =
    item.section === 'doing' ||
    (item.section === 'wait' &&
      (Boolean(typeof item.advice === 'string' && item.advice.trim()) || Boolean(waitFallbackDetail(item))));
  const moveTailToDetail = compact && hasDetail;

  const detailEl =
    item.section === 'wait'
      ? renderWaitDetail(item, moveTailToDetail ? tailEl : null)
      : item.section === 'doing'
        ? renderDoingDetail(item, moveTailToDetail ? tailEl : null, stacked)
        : stacked
          ? renderDoneDetail(tailEl)
          : null;
  const rowTail = !moveTailToDetail && !stacked ? tailEl : null;

  const content = (
    <>
      <div className={`home-catchup__row${item.section === 'done' ? ' home-catchup__row--done' : ''}`}>
        {stacked ? null : (
          <span className={`home-catchup__label home-catchup__label--${item.section}`}>
            {SECTION_LABELS[item.section]}
          </span>
        )}
        <Text as="span" className="home-catchup__title">{title}</Text>
        {rowTail}
      </div>
      {detailEl}
    </>
  );

  return (
    <li className="home-catchup__item">
      {href ? (
        <a className="home-catchup__link" href={href}>
          {content}
        </a>
      ) : (
        <span className="home-catchup__link home-catchup__link--disabled" aria-disabled="true">
          {content}
        </span>
      )}
    </li>
  );
}
