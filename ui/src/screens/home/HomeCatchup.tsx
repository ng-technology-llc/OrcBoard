/**
 * 首页简报块（HomeCatchup）与视口停留「看过」追踪
 *
 * 规范：docs/design/home.md「简报块」一节（#2270 照排版示范第二版重做）。
 * - 直接按 /api/catchup 的 keys 顺序画，项目按 keys 里连续的同项目分组，「另有 N 件」用 more。
 * - items 为空不画；items 不为空就画顶部（档位圆点 + 加粗档位名 + 大字句 + 自你…上次查看以来）。
 * - 末尾「查看全部（另有 N 件）›」在原位展开其余可见件；简报块或焦点卡在视口里满 2 秒后 POST /api/catchup/shown。
 * 不变式：除 as const 外禁止一切类型断言。文件不超过 400 行。
 */

import React, { useEffect, useMemo, useState } from 'react';
import { ApiError } from '../../api/client';
import { postCatchupShown } from '../../api/endpoints/catchup';
import type { ApiCatchup, CatchupItem } from '../../api/gen/endpoints/catchup';
import { clock } from '../../model/time';
import { Text } from '../../parts/Text';
import { useWidth } from '../../ui/useWidth';
import type { HomeBoardInput } from './home-types';
import { extractProjects, getProjectName } from './home-utils';
import {
  buildProjectRequestIds,
  catchupItemHref,
  HomeCatchupRow,
  isProblemItem,
} from './HomeCatchupRow';

const SHOWN_DELAY_MS = 2000;
const MAX_SHOWN_BATCH = 200;
const COMPACT_MAX_WIDTH = 480;

/** 一次会话内已记过看过的 key，跨路由切换保留，不重复发送 POST /api/catchup/shown */
const sessionSentKeys = new Set<string>();

export interface UseCatchupShownOptions {
  target?: Element | null;
  targetRoot?: React.RefObject<Element | null>;
  targetSelector?: string;
  keys: readonly string[];
  enabled: boolean;
  readonlyBlocked: boolean;
  onReadonly: () => void;
}

/**
 * 当目标元素在视口里且页面在前台满 2 秒时，把尚未发送过的 keys 发往 POST /api/catchup/shown。
 * jsdom 等缺少 IntersectionObserver 的环境下静默退化为不在视口。
 */
export function useCatchupShown({
  target, targetRoot, targetSelector, keys, enabled, readonlyBlocked, onReadonly,
}: UseCatchupShownOptions): void {
  const [inView, setInView] = useState(false);
  const [isHidden, setIsHidden] = useState<boolean>(() => (typeof document !== 'undefined' ? document.hidden : false));

  const pendingSig = useMemo(() => {
    const out: string[] = [];
    const seen = new Set<string>();
    for (const k of keys) {
      if (!k || sessionSentKeys.has(k) || seen.has(k)) continue;
      seen.add(k);
      out.push(k);
    }
    return out.join('\n');
  }, [keys]);

  useEffect(() => {
    if (typeof document === 'undefined') return;
    const sync = () => setIsHidden(document.hidden);
    document.addEventListener('visibilitychange', sync);
    return () => document.removeEventListener('visibilitychange', sync);
  }, []);

  useEffect(() => {
    const rootEl = targetRoot?.current ?? null;
    const resolved = target ?? (rootEl && targetSelector ? rootEl.querySelector(targetSelector) : null);
    if (!enabled || !resolved || typeof IntersectionObserver === 'undefined') return;
    const observer = new IntersectionObserver((entries) => {
      const last = entries[entries.length - 1];
      if (last) setInView(last.isIntersecting);
    });
    observer.observe(resolved);
    return () => {
      observer.disconnect();
      setInView(false);
    };
  }, [target, targetRoot, targetSelector, enabled]);

  useEffect(() => {
    if (!enabled || readonlyBlocked || !inView || isHidden || !pendingSig) return;
    const candidates = pendingSig.split('\n').filter((k) => k && !sessionSentKeys.has(k));
    if (candidates.length === 0) return;

    const timer = setTimeout(() => {
      if (typeof document !== 'undefined' && document.hidden) return;
      const fresh = candidates.filter((k) => !sessionSentKeys.has(k));
      if (fresh.length === 0) return;
      for (const k of fresh) sessionSentKeys.add(k);
      for (let i = 0; i < fresh.length; i += MAX_SHOWN_BATCH) {
        const batch = fresh.slice(i, i + MAX_SHOWN_BATCH);
        void postCatchupShown({ keys: batch, via: 'board' }).catch((err: unknown) => {
          if (err instanceof ApiError && err.status === 403) onReadonly();
          else for (const k of batch) sessionSentKeys.delete(k);
        });
      }
    }, SHOWN_DELAY_MS);

    return () => clearTimeout(timer);
  }, [enabled, readonlyBlocked, inView, isHidden, pendingSig, onReadonly]);
}

type TierKind = 'problem' | 'attention' | 'ok';
type CompactLeadTone = 'problem' | 'attention' | 'doing' | 'done' | 'ok';

interface CatchupHeader {
  tierKind: TierKind;
  tierLabel: string;
  summary: string;
  compactTone: CompactLeadTone;
  compactPrefix: string;
  compactParts: readonly string[];
  sinceLine: string | null;
}

/**
 * 顶部档位、大字句与上次查看提示（宽屏两行+上次查看，窄屏 <1024 按效果图缩成一行）。
 * 后端 domain/catchup.py 有同一份，改时一起改
 */
function summarizeCatchupHeader(allItems: readonly CatchupItem[], lastShownAt: string | null): CatchupHeader {
  const visible = allItems.filter((item) => !item.all);
  const hasProblem = allItems.some(isProblemItem);
  const waitCount = visible.filter((item) => item.section === 'wait').length;
  const doingCount = visible.filter((item) => item.section === 'doing').length;
  const doneCount = visible.filter((item) => item.section === 'done').length;
  const unseen = visible.filter((item) => item.changed).length;

  const tierKind: TierKind = hasProblem ? 'problem' : waitCount > 0 ? 'attention' : 'ok';
  const tierLabel = tierKind === 'problem' ? '出问题' : tierKind === 'attention' ? '需要关注' : '正常';

  const stamp = clock(lastShownAt);
  const sinceLine = stamp ? `自你 ${stamp} 上次查看以来` : null;

  const noFreshChange = sinceLine !== null && unseen === 0;
  const compactTone: CompactLeadTone = hasProblem
    ? 'problem'
    : waitCount > 0
      ? 'attention'
      : doingCount > 0
        ? 'doing'
        : !noFreshChange && doneCount > 0
          ? 'done'
          : 'ok';
  const compactPrefix =
    compactTone === 'problem'
      ? '▲ '
      : compactTone === 'attention'
        ? '● '
        : compactTone === 'doing'
          ? '✻ '
          : compactTone === 'done'
            ? '✓ '
            : '';

  if (noFreshChange) {
    const rest: string[] = [];
    const compact: string[] = [];
    if (waitCount > 0) {
      rest.push(`${waitCount} 件事等你决定`); // copy-ok: #2270 照后端 _first_lines 写法
      compact.push(`${waitCount} 件等你决定`); // copy-ok: #2456 验收规定手机块头写「件等你决定」（照效果图）
    }
    if (doingCount > 0) {
      rest.push(`${doingCount} 件事在进行`); // copy-ok: #2270 照后端 _first_lines 写法
      compact.push(`${doingCount} 件在进行`);
    }
    const summary = rest.length > 0 ? `${rest.join('，')}，没有新进展` : '没有新进展';
    compact.push('没有新进展');
    return { tierKind, tierLabel, summary, compactTone, compactPrefix, compactParts: compact, sinceLine };
  }

  const halves: string[] = [];
  const compact: string[] = [];
  if (waitCount > 0) {
    halves.push(`${waitCount} 件事等你决定`); // copy-ok: #2270 照后端 _first_lines 写法
    compact.push(`${waitCount} 件等你决定`); // copy-ok: #2456 验收规定手机块头写「件等你决定」（照效果图）
  } else if (doingCount > 0) {
    halves.push(`${doingCount} 件事在进行`); // copy-ok: #2270 照后端 _first_lines 写法
    compact.push(`${doingCount} 件在进行`);
  }
  if (doneCount > 0) {
    halves.push(`${doneCount} 件已完成`);
    compact.push(`${doneCount} 件已完成`);
  }

  const fallback = sinceLine !== null ? '没有新进展' : '现在没有要处理的事';
  const summary = halves.length > 0 ? halves.join('，') : fallback;
  if (compact.length === 0) compact.push(fallback);

  return { tierKind, tierLabel, summary, compactTone, compactPrefix, compactParts: compact, sinceLine };
}

interface ProjectGroup {
  project: string;
  items: CatchupItem[];
}

function groupConsecutiveByProject(items: readonly CatchupItem[]): ProjectGroup[] {
  const groups: ProjectGroup[] = [];
  for (const item of items) {
    const prev = groups[groups.length - 1];
    if (prev && prev.project === item.project) {
      prev.items.push(item);
    } else {
      groups.push({ project: item.project, items: [item] });
    }
  }
  return groups;
}

function buildProjectIdLookup(board: HomeBoardInput | null | undefined): Map<string, string> {
  const map = new Map<string, string>();
  for (const proj of extractProjects(board)) {
    const id = proj.id?.trim();
    if (!id) continue;
    for (const name of [getProjectName(proj), id]) {
      if (name && !map.has(name)) map.set(name, id);
    }
  }
  return map;
}

export interface HomeCatchupProps {
  board: HomeBoardInput | null | undefined;
  catchup: ApiCatchup | undefined;
  offline?: boolean;
  readonlyBlocked: boolean;
  onReadonly: () => void;
}

export function HomeCatchup({
  board,
  catchup,
  offline = false,
  readonlyBlocked,
  onReadonly,
}: HomeCatchupProps): React.JSX.Element | null {
  const { width, isNarrow } = useWidth();
  const compact = width <= COMPACT_MAX_WIDTH;
  const [expanded, setExpanded] = useState(false);
  const [blockEl, setBlockEl] = useState<HTMLElement | null>(null);

  const allItems = useMemo(() => catchup?.items ?? [], [catchup]);

  const { keyedItems, extraItems } = useMemo(() => {
    const byKey = new Map<string, CatchupItem>();
    for (const item of allItems) {
      if (!byKey.has(item.key)) byKey.set(item.key, item);
    }
    const keyed: CatchupItem[] = [];
    const keyedSet = new Set<string>();
    for (const key of catchup?.keys ?? []) {
      if (keyedSet.has(key)) continue;
      const found = byKey.get(key);
      if (found) {
        keyedSet.add(key);
        keyed.push(found);
      }
    }
    const extra = allItems.filter((item) => !item.all && !keyedSet.has(item.key));
    return { keyedItems: keyed, extraItems: extra };
  }, [allItems, catchup]);

  const drawnItems = useMemo(
    () => (expanded ? [...keyedItems, ...extraItems] : keyedItems),
    [expanded, keyedItems, extraItems],
  );
  const groups = useMemo(() => groupConsecutiveByProject(drawnItems), [drawnItems]);
  const drawnKeys = useMemo(() => drawnItems.map((item) => item.key), [drawnItems]);

  useCatchupShown({
    target: drawnItems.length > 0 ? blockEl : null,
    keys: drawnKeys,
    enabled: drawnItems.length > 0 && !offline,
    readonlyBlocked,
    onReadonly,
  });

  const projectIds = useMemo(() => buildProjectIdLookup(board), [board]);
  const projectReqIds = useMemo(() => buildProjectRequestIds(board), [board]);

  if (allItems.length === 0) return null;

  const header = summarizeCatchupHeader(allItems, catchup?.last_shown_at ?? null);
  const moreTotal = catchup?.more ?? 0;
  const hasMore = moreTotal > 0;

  return (
    <>
      {isNarrow ? (
        <h2 className="group-title home-group-title home-catchup__group-title">
          {header.sinceLine ?? '进展'}
        </h2>
      ) : null}
      <section
        ref={setBlockEl}
        className={`card home-catchup${offline ? ' home-catchup--offline' : ''}`}
        data-home-block="catchup"
        aria-label="进展简报"
      >
        {isNarrow ? (
          <p className="home-catchup__compact-head">
            <Text
              as="span"
              className={`home-catchup__compact-lead home-catchup__compact-lead--${header.compactTone}`}
            >
              {`${header.compactPrefix}${header.compactParts[0] ?? ''}`}
            </Text>
            {header.compactParts.length > 1 ? (
              <Text as="span" className="home-catchup__compact-rest">
                {` · ${header.compactParts.slice(1).join(' · ')}`}
              </Text>
            ) : null}
          </p>
        ) : (
          <>
            <div className="home-catchup__head">
              <span
                className={`home-catchup__dot home-catchup__dot--${header.tierKind}`}
                aria-hidden="true"
              />
              <span className="home-catchup__tier">{header.tierLabel}</span>
            </div>
            <Text as="p" className="home-catchup__summary">{header.summary}</Text>
            {header.sinceLine ? <p className="home-catchup__since">{header.sinceLine}</p> : null}
          </>
        )}
        {groups.map((grp, idx) => (
          <div key={`${idx}-${grp.project}`} className="home-catchup__group">
            <Text as="h3" className="home-catchup__proj">{grp.project}</Text>
            <ul className="home-catchup__list">
              {grp.items.map((item) => (
                <HomeCatchupRow
                  key={item.key}
                  item={item}
                  href={catchupItemHref(item, offline, isNarrow, projectIds, projectReqIds)}
                  compact={compact}
                  isNarrow={isNarrow}
                />
              ))}
            </ul>
          </div>
        ))}
        {hasMore ? (
          <button
            type="button"
            className="home-catchup__more"
            aria-expanded={expanded}
            disabled={offline}
            onClick={() => setExpanded((prev) => !prev)}
          >
            {expanded ? '收起' : `查看全部（另有 ${moreTotal} 件）`}
          </button>
        ) : null}
      </section>
    </>
  );
}

export default HomeCatchup;
